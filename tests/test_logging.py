"""What the engine logs, and at which level (specs/project.md "Log levels")."""

from __future__ import annotations

import asyncio
import logging

import pytest

from asr_engine._logging import setup_logging

_UTTERANCES = [
    {"text": "the sky is blue", "start_s": 0.0, "end_s": 0.2},
    {"text": "submit", "start_s": 0.3, "end_s": 0.4},
]


def _messages(caplog: pytest.LogCaptureFixture, level: int) -> list[str]:
    """The engine's messages at exactly *level*, without the audio format line."""
    return [
        r.getMessage()
        for r in caplog.records
        if r.name.startswith("asr_engine")
        and r.levelno == level
        and not r.getMessage().startswith("Audio format")
    ]


def _above_debug(caplog: pytest.LogCaptureFixture) -> str:
    return "\n".join(
        r.getMessage() for r in caplog.records if r.levelno > logging.DEBUG
    )


@pytest.mark.asyncio
async def test_a_listen_logs_its_start_and_end_and_no_transcript_above_debug(
    fake_engine_factory, caplog: pytest.LogCaptureFixture
) -> None:
    engine = fake_engine_factory(_UTTERANCES, trigger_words=["submit"])
    with caplog.at_level(logging.DEBUG, logger="asr_engine"):
        await engine.listen(mode="trigger_word")

    assert _messages(caplog, logging.INFO) == [
        "Listen started (mode 'trigger_word')",
        "ASR module 'fake' connected",
        "Listen ended (trigger_word)",
    ]
    assert "sky" not in _above_debug(caplog)
    debug = _messages(caplog, logging.DEBUG)
    assert "ASR interim: the sky" in debug
    assert "ASR final: the sky is blue" in debug
    assert "ASR segment (trigger_word): the sky is blue" in debug


@pytest.mark.asyncio
async def test_a_listen_that_is_stopped_says_it_had_no_segment(
    fake_engine_factory, caplog: pytest.LogCaptureFixture
) -> None:
    engine = fake_engine_factory([])
    with caplog.at_level(logging.INFO, logger="asr_engine"):
        listening = asyncio.create_task(engine.listen(mode="utterance"))
        while not engine.status()["connected"]:
            await asyncio.sleep(0.01)
        await engine.stop()
        with pytest.raises(RuntimeError):
            await listening

    assert _messages(caplog, logging.INFO)[-1] == "Listen ended (without a segment)"


@pytest.mark.asyncio
async def test_an_always_on_session_logs_its_lifecycle_once(
    fake_engine_factory, caplog: pytest.LogCaptureFixture
) -> None:
    engine = fake_engine_factory([])
    with caplog.at_level(logging.INFO, logger="asr_engine"):
        await engine.start()
        while not engine.status()["connected"]:
            await asyncio.sleep(0.01)
        # A module that drops and recovers; a repeated report is not a change.
        engine.set_connected(False)
        engine.set_connected(False)
        engine.set_connected(True)
        await engine.start_dictation(segmentation_mode="timeout")
        await engine.stop_dictation()
        await engine.start_dictation(segmentation_mode="trigger_word")
        await engine.stop()  # ends the dictation too
        await engine.stop()  # already stopped: nothing to say

    assert _messages(caplog, logging.INFO) == [
        "ASR engine started (module 'fake')",
        "ASR module 'fake' connected",
        "ASR module 'fake' disconnected",
        "ASR module 'fake' connected",
        "Dictation started (mode 'timeout')",
        "Dictation ended",
        "Dictation started (mode 'trigger_word')",
        "Dictation ended",
        "ASR engine stopped",
    ]


@pytest.mark.parametrize(("level", "shown"), [("INFO", False), ("DEBUG", True)])
def test_http_requests_show_only_when_debugging(
    monkeypatch: pytest.MonkeyPatch, level: str, shown: bool
) -> None:
    # As in a new process: basicConfig does nothing on a root that has handlers,
    # and pytest puts its own there.
    root, httpx = logging.getLogger(), logging.getLogger("httpx")
    monkeypatch.setattr(root, "handlers", [])
    levels = root.level, httpx.level
    httpx.setLevel(logging.NOTSET)
    try:
        setup_logging(level)
        assert httpx.isEnabledFor(logging.INFO) is shown
        assert logging.getLogger("asr_engine.engine").isEnabledFor(logging.INFO)
    finally:
        root.setLevel(levels[0])
        httpx.setLevel(levels[1])
