from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping

from asr_engine.audio import DEFAULT_AUDIO_FORMAT, AudioFormat, EndOfSpeech
from asr_engine.modules.base import (
    AudioQueue,
    ConnectedCallback,
    SpeechUtterance,
    UtteranceCallback,
    connection_failure_level,
)
from asr_engine.modules.deepgram._config import KEY_FIELD, DeepgramModule
from asr_engine.modules.fields import Field

log = logging.getLogger(__name__)


class DeepgramV1Module(DeepgramModule):
    """ASR module backed by the Deepgram Listen v1 WebSocket API.

    Uses Nova-3 (or any v1-compatible model) with is_final-based segment
    detection. Supports language selection, punctuation, and interim results.

    is_final=True (Deepgram segment finality) maps to SpeechUtterance.is_final=True.
    This fires whenever Deepgram commits a transcript chunk — more reliable than
    speech_final, which depends on endpointing configuration and model support.

    Recommended models: nova-3, nova-2, enhanced, base.
    Use deepgram-v2 for Flux / built-in turn detection.
    """

    SUPPORTED_SAMPLE_RATES = frozenset({8000, 16000, 24000, 44100, 48000})
    SUPPORTED_CHANNELS = frozenset({1})
    SUPPORTED_ENCODINGS = frozenset({"linear16", "mulaw"})
    DEFAULT_SAMPLE_RATE = 16000
    DEFAULT_CHANNELS = 1
    DEFAULT_ENCODING = "linear16"
    VAD_GATING = "supported"

    title = "Deepgram Nova"
    fields = (
        KEY_FIELD,
        Field("model", "string", "The Deepgram v1 model.", default="nova-3"),
        Field(
            "language",
            "string",
            "The language, as a BCP-47 code, or 'multi' to detect it.",
            default="multi",
        ),
        Field(
            "punctuate",
            "boolean",
            "Add punctuation to the transcripts.",
            default=True,
            advanced=True,
        ),
        Field(
            "interim_results",
            "boolean",
            "Send interim transcripts while a sentence is spoken.",
            default=True,
            advanced=True,
        ),
    )

    def __init__(
        self, config: dict, *, secrets: Mapping[str, str] | None = None
    ) -> None:
        super().__init__(config)
        values = self.validated(config)
        self.imports(config)
        self._api_key: str = self.resolve_api_key(config, secrets)
        self._model: str = values["model"]
        self._language: str = values["language"]
        self._punctuate: bool = values["punctuate"]
        self._interim_results: bool = values["interim_results"]

        self._stop_event = asyncio.Event()
        self._conn: object | None = None  # the open connection, for finalize()

    async def start(
        self,
        audio_queue: AudioQueue,
        on_utterance: UtteranceCallback,
        on_connected: ConnectedCallback | None = None,
        *,
        audio_format: AudioFormat = DEFAULT_AUDIO_FORMAT,
    ) -> None:
        from deepgram import AsyncDeepgramClient
        from deepgram.core.events import EventType
        from deepgram.listen.v1.types.listen_v1results import ListenV1Results

        self._stop_event.clear()
        client = AsyncDeepgramClient(api_key=self._api_key)
        attempt = 0

        while not self._stop_event.is_set():
            try:
                async with client.listen.v1.connect(
                    model=self._model,
                    encoding=audio_format.encoding,
                    sample_rate=str(audio_format.sample_rate),
                    channels=str(audio_format.channels),
                    language=self._language,
                    punctuate=str(self._punctuate).lower(),
                    interim_results=str(self._interim_results).lower(),
                ) as conn:
                    attempt = 0
                    self._conn = conn
                    if on_connected:
                        on_connected(True)
                    try:

                        async def on_message(msg: object) -> None:
                            if not isinstance(msg, ListenV1Results):
                                return
                            alternatives = msg.channel.alternatives
                            if not alternatives:
                                return
                            transcript = alternatives[0].transcript
                            if not transcript:
                                return
                            confidence = alternatives[0].confidence
                            # is_final=True means Deepgram has committed this segment
                            # and its transcript won't change. speech_final is not used
                            # because it depends on endpointing configuration and is not
                            # reliably set by all models (notably nova-3).
                            is_final = bool(msg.is_final)
                            await on_utterance(
                                SpeechUtterance(
                                    transcript=transcript,
                                    is_final=is_final,
                                    confidence=confidence,
                                )
                            )

                        async def on_error(error: object) -> None:
                            # The SDK reports a broken connection here, then ends
                            # the session; start() reconnects.
                            log.warning("deepgram-v1: connection error: %s", error)

                        conn.on(EventType.MESSAGE, on_message)
                        conn.on(EventType.ERROR, on_error)

                        listen_task = asyncio.create_task(conn.start_listening())
                        audio_task = asyncio.create_task(
                            self._audio_loop(conn, audio_queue)
                        )

                        done, pending = await asyncio.wait(
                            {listen_task, audio_task},
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        for task in pending:
                            task.cancel()
                            try:
                                await task
                            except (asyncio.CancelledError, Exception):
                                pass

                        for task in done:
                            exc = task.exception()
                            if exc is not None:
                                raise exc
                    finally:
                        self._conn = None
                        if on_connected:
                            on_connected(False)

            except Exception as e:
                if self._stop_event.is_set():
                    break
                delay = min(2**attempt, 8)
                attempt += 1
                log.log(
                    connection_failure_level(e),
                    "deepgram-v1: connection error (attempt %d, retrying in %ds): %s",
                    attempt,
                    delay,
                    e or type(e).__name__,
                )
                await self._drain_queue_for(audio_queue, delay)

    _KEEPALIVE_TIMEOUT: float = 5.0

    async def _audio_loop(
        self,
        conn: object,
        audio_queue: AudioQueue,
    ) -> None:
        """Send audio chunks; flush on an end-of-speech marker; send KeepAlive on
        silence. Exits immediately on stop()."""
        stop_task = asyncio.create_task(self._stop_event.wait())
        try:
            while True:
                get_task = asyncio.create_task(audio_queue.get())
                done, _ = await asyncio.wait(
                    {get_task, stop_task},
                    timeout=self._KEEPALIVE_TIMEOUT,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if stop_task in done or self._stop_event.is_set():
                    get_task.cancel()
                    try:
                        await get_task
                    except (asyncio.CancelledError, Exception):
                        pass
                    break
                if get_task in done:
                    item = get_task.result()
                    if isinstance(item, EndOfSpeech):
                        await self.finalize()
                    else:
                        await conn.send_media(item)  # type: ignore[union-attr]
                else:
                    # No audio for _KEEPALIVE_TIMEOUT seconds — keep the connection alive.
                    get_task.cancel()
                    try:
                        await get_task
                    except (asyncio.CancelledError, Exception):
                        pass
                    # v1 has a public send_keep_alive() method.
                    await conn.send_keep_alive()  # type: ignore[union-attr]
        finally:
            stop_task.cancel()
            try:
                await stop_task
            except (asyncio.CancelledError, Exception):
                pass

    async def finalize(self) -> None:
        """End of a VAD-gated utterance: ask Deepgram to flush.

        ``Finalize`` makes the server commit the audio it has received and answer
        with a normal ``is_final`` result on the receive path; the connection and
        its context are kept. See specs/vad.md "Per-module finalize()".
        """
        conn = self._conn
        if conn is not None:
            await conn.send_finalize()  # type: ignore[attr-defined]

    async def _drain_queue_for(
        self,
        audio_queue: AudioQueue,
        duration: float,
    ) -> None:
        """Drain audio_queue for *duration* seconds to prevent unbounded growth.

        End-of-speech markers are discarded with the audio they follow."""
        loop = asyncio.get_event_loop()
        deadline = loop.time() + duration
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            try:
                await asyncio.wait_for(audio_queue.get(), timeout=min(remaining, 0.1))
            except asyncio.TimeoutError:
                pass

    async def stop(self) -> None:
        self._stop_event.set()
