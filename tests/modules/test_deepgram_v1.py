"""Unit tests for DeepgramV1Module — Plan 05."""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from asr_engine.config import ConfigError, MissingSecretError
from asr_engine.modules.base import AudioQueue, SpeechUtterance
from asr_engine.modules.deepgram.v1 import DeepgramV1Module

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def make_v1_results(
    transcript: str,
    is_final: bool = True,
    confidence: float = 0.9,
) -> Any:
    """Build a minimal ListenV1Results-like object via .construct().

    Nested objects are passed as plain dicts so that UncheckedBaseModel.construct()
    can call model_construct(**dict) on them correctly (passing model instances fails
    because **instance is not a mapping).
    """
    from deepgram.listen.v1.types.listen_v1results import ListenV1Results

    return ListenV1Results.construct(
        type="Results",
        channel_index=[0],
        duration=1.0,
        start=0.0,
        is_final=is_final,
        speech_final=None,
        channel={
            "alternatives": [
                {"transcript": transcript, "confidence": confidence, "words": []}
            ]
        },
        metadata={
            "request_id": "req-1",
            "model_uuid": "uuid-1",
            "model_info": {"name": "nova-3", "version": "1.0", "arch": "general"},
        },
        from_finalize=None,
        entities=None,
    )


def _make_mock_conn(messages: list[Any]) -> MagicMock:
    """Mock AsyncV1SocketClient: emit messages then block until cancelled."""
    from deepgram.core.events import EventType

    conn = MagicMock()
    conn.send_media = AsyncMock()
    conn.send_keep_alive = AsyncMock()
    conn.send_close_stream = AsyncMock()
    callbacks: dict = {}

    def register(event, cb):
        callbacks.setdefault(event, []).append(cb)

    conn.on.side_effect = register

    async def start_listening():
        for msg in messages:
            for cb in callbacks.get(EventType.MESSAGE, []):
                result = cb(msg)
                if asyncio.iscoroutine(result):
                    await result
        await asyncio.Event().wait()

    conn.start_listening = start_listening
    return conn


# ---------------------------------------------------------------------------
# __init__ — config validation
# ---------------------------------------------------------------------------


def test_init_without_the_key_in_its_variable_names_the_variable(monkeypatch) -> None:
    monkeypatch.delenv("DEEPGRAM_API_KEY")
    with pytest.raises(MissingSecretError, match="DEEPGRAM_API_KEY") as error:
        DeepgramV1Module(config={})
    assert error.value.variable == "DEEPGRAM_API_KEY"


def test_init_a_key_given_in_code_is_used_before_the_environment() -> None:
    module = DeepgramV1Module(config={}, secrets={"DEEPGRAM_API_KEY": "from-code"})
    assert module._api_key == "from-code"


def test_init_a_key_written_in_the_config_is_refused() -> None:
    with pytest.raises(ConfigError, match="keep the key in an environment variable"):
        DeepgramV1Module(config={"api_key": "sk-test"})


@pytest.mark.asyncio
async def test_connects_with_the_default_settings() -> None:
    assert await _connect_params({}) == {
        "model": "nova-3",
        "encoding": "linear16",
        "sample_rate": "16000",
        "channels": "1",
        "language": "multi",
        "punctuate": "true",
        "interim_results": "true",
    }


@pytest.mark.asyncio
async def test_connects_with_the_configured_settings() -> None:
    params = await _connect_params(
        {
            "model": "nova-2",
            "language": "fr",
            "punctuate": False,
            "interim_results": False,
        }
    )
    fields = ("model", "language", "punctuate", "interim_results")
    assert {k: params[k] for k in fields} == {
        "model": "nova-2",
        "language": "fr",
        "punctuate": "false",
        "interim_results": "false",
    }


@pytest.mark.parametrize(
    ("fields", "named"),
    [
        ({"model": 3}, "model"),
        ({"model": ""}, "model"),
        ({"language": None}, "language"),
        ({"language": ["en"]}, "language"),
        ({"punctuate": "false"}, "punctuate"),
        ({"punctuate": 1}, "punctuate"),
        ({"interim_results": "true"}, "interim_results"),
    ],
)
def test_init_a_field_of_the_wrong_type_or_range_fails_at_construction(
    fields: dict, named: str
) -> None:
    # Before reaching the SDK, where it would surface as an unrelated TypeError
    # or a rejected connection once the engine has started.
    with pytest.raises(ValueError, match=f"Deepgram Nova module '{named}'"):
        DeepgramV1Module(config={**fields})


# ---------------------------------------------------------------------------
# _drain_queue_for
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_drain_queue_for_removes_items() -> None:
    m = DeepgramV1Module(config={})
    q: AudioQueue = asyncio.Queue()
    for _ in range(5):
        q.put_nowait(b"chunk")
    await m._drain_queue_for(q, duration=0.05)
    assert q.empty()


@pytest.mark.asyncio
async def test_drain_queue_for_returns_after_duration() -> None:
    import time

    m = DeepgramV1Module(config={})
    q: AudioQueue = asyncio.Queue()
    start = time.monotonic()
    await m._drain_queue_for(q, duration=0.15)
    assert time.monotonic() - start >= 0.14


# ---------------------------------------------------------------------------
# _audio_loop
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_audio_loop_sends_chunks() -> None:
    m = DeepgramV1Module(config={})
    conn = MagicMock()
    conn.send_media = AsyncMock()
    conn.send_keep_alive = AsyncMock()

    q: AudioQueue = asyncio.Queue()
    q.put_nowait(b"frame1")
    q.put_nowait(b"frame2")

    async def stopper():
        while conn.send_media.call_count < 2:
            await asyncio.sleep(0)
        await m.stop()

    await asyncio.gather(m._audio_loop(conn, q), stopper())

    assert conn.send_media.call_count == 2
    conn.send_media.assert_any_call(b"frame1")
    conn.send_media.assert_any_call(b"frame2")


@pytest.mark.asyncio
async def test_audio_loop_sends_keepalive_on_timeout() -> None:
    m = DeepgramV1Module(config={})
    m._KEEPALIVE_TIMEOUT = 0.05
    conn = MagicMock()
    conn.send_media = AsyncMock()

    keepalive_sent = asyncio.Event()

    async def _track_keepalive():
        keepalive_sent.set()

    conn.send_keep_alive = AsyncMock(side_effect=_track_keepalive)

    q: AudioQueue = asyncio.Queue()

    async def stopper():
        await asyncio.wait_for(keepalive_sent.wait(), timeout=5.0)
        await m.stop()

    await asyncio.gather(m._audio_loop(conn, q), stopper())
    conn.send_keep_alive.assert_called()


@pytest.mark.asyncio
async def test_audio_loop_exits_when_stopped() -> None:
    m = DeepgramV1Module(config={})
    await m.stop()

    conn = MagicMock()
    conn.send_media = AsyncMock()
    conn.send_keep_alive = AsyncMock()

    await m._audio_loop(conn, asyncio.Queue())

    conn.send_media.assert_not_called()
    conn.send_keep_alive.assert_not_called()


# ---------------------------------------------------------------------------
# on_message dispatch
# ---------------------------------------------------------------------------


async def _run_with_messages(messages, module_config=None):
    received: list[SpeechUtterance] = []

    async def on_result(r: SpeechUtterance) -> None:
        received.append(r)

    conn = _make_mock_conn(messages)
    m = DeepgramV1Module(config=module_config or {})

    with patch("deepgram.AsyncDeepgramClient") as MockClient:
        mc = MockClient.return_value
        mc.listen.v1.connect.return_value.__aenter__ = AsyncMock(return_value=conn)
        mc.listen.v1.connect.return_value.__aexit__ = AsyncMock(return_value=False)

        async def run_and_stop():
            while not received:
                await asyncio.sleep(0)
            await m.stop()

        await asyncio.gather(m.start(asyncio.Queue(), on_result), run_and_stop())

    return received


@pytest.mark.asyncio
async def test_on_message_interim_emits_non_final_result() -> None:
    received = await _run_with_messages(
        [make_v1_results("hello", is_final=False, confidence=0.8)]
    )
    assert len(received) == 1
    assert received[0].transcript == "hello"
    assert received[0].is_final is False
    assert received[0].confidence == pytest.approx(0.8)


@pytest.mark.asyncio
async def test_on_message_is_final_emits_final_result() -> None:
    """is_final=True → SpeechUtterance.is_final=True (segment committed by Deepgram)."""
    received = await _run_with_messages(
        [make_v1_results("goodbye", is_final=True, confidence=0.95)]
    )
    assert len(received) == 1
    assert received[0].transcript == "goodbye"
    assert received[0].is_final is True
    assert received[0].confidence == pytest.approx(0.95)


@pytest.mark.asyncio
async def test_on_message_empty_transcript_is_discarded() -> None:
    received = await _run_with_messages(
        [
            make_v1_results("", is_final=False),
            make_v1_results("hi", is_final=False, confidence=0.5),
        ]
    )
    assert len(received) == 1
    assert received[0].transcript == "hi"


@pytest.mark.asyncio
async def test_on_message_non_results_is_ignored() -> None:
    from deepgram.listen.v1.types.listen_v1metadata import ListenV1Metadata

    metadata_msg = ListenV1Metadata.construct(
        type="Metadata",
        transaction_key="tk",
        request_id="req-1",
        sha256="abc",
        created="2024-01-01",
        duration=0.0,
        channels=1,
    )
    received = await _run_with_messages(
        [metadata_msg, make_v1_results("actual", is_final=False, confidence=0.7)]
    )
    assert len(received) == 1
    assert received[0].transcript == "actual"


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


def test_deepgram_v1_registered_in_registry() -> None:
    from asr_engine.modules import resolve_module_class

    assert resolve_module_class("deepgram-v1") is DeepgramV1Module


# ---------------------------------------------------------------------------
# VAD gating — the end-of-speech marker (specs/vad.md)
# ---------------------------------------------------------------------------


class _RecordingConn:
    """A connection that records what the module sends, in order."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, Any]] = []

    def on(self, event: Any, callback: Any) -> None:
        pass

    async def start_listening(self) -> None:
        await asyncio.Event().wait()

    async def send_media(self, data: bytes) -> None:
        self.sent.append(("media", data))

    async def send_finalize(self) -> None:
        self.sent.append(("finalize", None))

    async def send_keep_alive(self) -> None:
        self.sent.append(("keepalive", None))


@pytest.mark.asyncio
async def test_end_of_speech_sends_one_finalize_in_order_and_no_media() -> None:
    from asr_engine.audio import END_OF_SPEECH

    assert DeepgramV1Module.VAD_GATING == "supported"
    conn = _RecordingConn()
    m = DeepgramV1Module(config={})
    q: AudioQueue = asyncio.Queue()
    for item in (b"one", b"two", END_OF_SPEECH, b"three", END_OF_SPEECH):
        q.put_nowait(item)

    async def on_result(r: SpeechUtterance) -> None:
        pass

    with patch("deepgram.AsyncDeepgramClient") as MockClient:
        mc = MockClient.return_value
        mc.listen.v1.connect.return_value.__aenter__ = AsyncMock(return_value=conn)
        mc.listen.v1.connect.return_value.__aexit__ = AsyncMock(return_value=False)

        async def run_and_stop():
            while len(conn.sent) < 5:
                await asyncio.sleep(0)
            await m.stop()

        await asyncio.gather(m.start(q, on_result), run_and_stop())

    # The flush lands after the utterance's last chunk; the connection is kept
    # and the next utterance goes out on it.
    assert conn.sent == [
        ("media", b"one"),
        ("media", b"two"),
        ("finalize", None),
        ("media", b"three"),
        ("finalize", None),
    ]


@pytest.mark.asyncio
async def test_end_of_speech_while_reconnecting_is_discarded() -> None:
    from asr_engine.audio import END_OF_SPEECH

    m = DeepgramV1Module(config={})
    q: AudioQueue = asyncio.Queue()
    q.put_nowait(b"chunk")
    q.put_nowait(END_OF_SPEECH)

    await m._drain_queue_for(q, 0.05)
    assert q.empty()
    await m.finalize()  # no connection: nothing to flush, and no error


async def _connect_params(config: dict) -> dict:
    """The parameters the module opens its Deepgram connection with."""
    m = DeepgramV1Module(config={**config})
    with patch("deepgram.AsyncDeepgramClient") as MockClient:
        connect = MockClient.return_value.listen.v1.connect
        connect.return_value.__aenter__ = AsyncMock(return_value=_RecordingConn())
        connect.return_value.__aexit__ = AsyncMock(return_value=False)

        async def on_result(r: SpeechUtterance) -> None:
            pass

        task = asyncio.create_task(m.start(asyncio.Queue(), on_result))
        while not connect.called:
            await asyncio.sleep(0)
        await m.stop()
        await task
    return connect.call_args.kwargs


# ---------------------------------------------------------------------------
# Failed connections
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "level"), [(401, logging.ERROR), (503, logging.WARNING)]
)
async def test_a_refused_key_is_an_error_and_an_outage_a_warning(
    caplog: pytest.LogCaptureFixture, status: int, level: int
) -> None:
    from deepgram.core.api_error import ApiError

    m = DeepgramV1Module({}, secrets={"DEEPGRAM_API_KEY": "k"})
    with (
        patch("deepgram.AsyncDeepgramClient") as client,
        caplog.at_level(logging.WARNING, logger="asr_engine"),
    ):
        client.return_value.listen.v1.connect.side_effect = ApiError(
            status_code=status, body="no"
        )
        task = asyncio.create_task(m.start(asyncio.Queue(), AsyncMock()))
        while not caplog.records:
            await asyncio.sleep(0.01)
        await m.stop()
        task.cancel()

    (record,) = caplog.records
    assert record.levelno == level
    assert record.getMessage().startswith(
        "deepgram-v1: connection error (attempt 1, retrying in 1s)"
    )
