"""Gateway STT config tests — honor stt.enabled: false from config.yaml."""

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
import hermes_yaml as yaml

from gateway.config import GatewayConfig, Platform, load_gateway_config
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource


def test_gateway_config_stt_disabled_from_dict_nested():
    config = GatewayConfig.from_dict({"stt": {"enabled": False}})
    assert config.stt_enabled is False


def test_load_gateway_config_bridges_stt_enabled_from_config_yaml(tmp_path, monkeypatch):
    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()
    (hermes_home / "config.yaml").write_text(
        yaml.safe_dump({"stt": {"enabled": False}}),
        encoding="utf-8",
    )

    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    config = load_gateway_config()

    assert config.stt_enabled is False


@pytest.mark.asyncio
async def test_enrich_message_with_transcription_returns_tuple_for_empty_content_placeholder():
    """A successful transcription whose caption is the empty-content placeholder
    must still return the ``(text, transcripts)`` tuple.

    The Discord adapter delivers a captionless voice note as the literal
    ``"(The user sent a message with no text content)"`` placeholder. When STT
    succeeds we strip that redundant placeholder and return just the transcript
    prefix — but the method's contract (and every caller, which unpacks the
    result as ``text, transcripts = ...``) requires a 2-tuple. Returning a bare
    string here raised ``ValueError: too many values to unpack`` and dropped the
    whole voice message on the floor.
    """
    from gateway.run import GatewayRunner

    runner = GatewayRunner.__new__(GatewayRunner)
    runner.config = GatewayConfig(stt_enabled=True)
    runner._has_setup_skill = lambda: False

    with patch(
        "speech.transcription.transcriber.transcribe_audio",
        return_value={
            "success": True,
            "transcript": "hello from a captionless voice note",
            "provider": "local_command",
        },
    ):
        result, transcripts = await runner._enrich_message_with_transcription(
            "(The user sent a message with no text content)",
            ["/tmp/voice.ogg"],
        )

    # The redundant placeholder is stripped, leaving only the transcript prefix.
    assert "hello from a captionless voice note" in result
    assert "(The user sent a message with no text content)" not in result
    # Crucially, the transcripts are still surfaced so callers can echo them.
    assert transcripts == ["hello from a captionless voice note"]


@pytest.mark.asyncio
async def test_enrich_message_with_transcription_guards_empty_transcript():
    """success=True with an empty/whitespace transcript must not emit empty
    quotes — it gets a sentinel note and is excluded from transcripts (#41603)."""
    from gateway.run import GatewayRunner

    runner = GatewayRunner.__new__(GatewayRunner)
    runner.config = GatewayConfig(stt_enabled=True)
    runner._has_setup_skill = lambda: False

    with patch(
        "speech.transcription.transcriber.transcribe_audio",
        return_value={"success": True, "transcript": "   \n\t", "provider": "local_command"},
    ):
        result, transcripts = await runner._enrich_message_with_transcription(
            "caption",
            ["/tmp/voice.ogg"],
        )

    assert "empty or inaudible" in result
    assert '""' not in result
    assert transcripts == []


@pytest.mark.asyncio
async def test_successful_transcription_keeps_the_audio_path_in_metadata():
    """Successful transcription keeps plain text in content and the clip path in display_metadata."""
    from gateway.response_filters import persisted_user_metadata_for_event
    from gateway.run import GatewayRunner

    runner = GatewayRunner.__new__(GatewayRunner)
    runner.config = GatewayConfig(stt_enabled=True)
    runner._has_setup_skill = lambda: False

    with patch(
        "speech.transcription.transcriber.transcribe_audio",
        return_value={
            "success": True,
            "transcript": "two cartons please",
            "provider": "local",
        },
    ):
        result, transcripts = await runner._enrich_message_with_transcription(
            "",
            ["/tmp/cache/audio/aud_abc123.ogg"],
        )

    assert result == "two cartons please"
    assert transcripts == ["two cartons please"]
    event = MessageEvent(
        text="",
        message_type=MessageType.VOICE,
        source=None,
        media_urls=["/tmp/cache/audio/aud_abc123.ogg"],
        media_types=["audio/ogg"],
    )
    assert persisted_user_metadata_for_event(event)["audio_paths"] == [
        "/tmp/cache/audio/aud_abc123.ogg"
    ]


@pytest.mark.asyncio
async def test_successful_transcription_returns_plain_text_without_audio_marker():
    """Successful STT delivers plain user speech with no untranscribed marker noise.

    The original audio path is persisted via ``display_metadata["audio_paths"]`` instead of being
    appended as ``[User sent audio: <path>]``, which collided with ``_build_media_placeholder`` and
    made agents re-transcribe already-transcribed voice notes.
    """
    from gateway.run import GatewayRunner

    runner = GatewayRunner.__new__(GatewayRunner)
    runner.config = GatewayConfig(stt_enabled=True)
    runner._has_setup_skill = lambda: False

    with patch(
        "speech.transcription.transcriber.transcribe_audio",
        return_value={"success": True, "transcript": "hello", "provider": "local"},
    ):
        result, _ = await runner._enrich_message_with_transcription(
            "",
            ["/tmp/cache/audio/aud_abc123.ogg"],
        )

    assert result == "hello"
    assert "[User sent audio:" not in result
    assert "The user sent a voice message" not in result


@pytest.mark.asyncio
async def test_persisted_user_metadata_keeps_rehomed_audio_paths():
    """Each STT-eligible clip path stays persisted in ``display_metadata`` off the prompt text."""
    from gateway.response_filters import persisted_user_metadata_for_event

    event = MessageEvent(
        text="",
        message_type=MessageType.VOICE,
        source=None,
        media_urls=["/tmp/cache/audio/aud_one.ogg", "/tmp/cache/audio/aud_two.ogg"],
        media_types=["audio/ogg", "audio/ogg"],
    )
    meta = persisted_user_metadata_for_event(event)
    assert meta["audio_paths"] == [
        "/tmp/cache/audio/aud_one.ogg",
        "/tmp/cache/audio/aud_two.ogg",
    ]


@pytest.mark.asyncio
async def test_empty_transcript_still_emits_no_media_marker():
    """The empty/inaudible sentinel (#41603) is unchanged by this fix.

    That branch deliberately does NOT surface a transcript, and it `continue`s
    before the append — so it must not start emitting a media marker either, or
    a silent clip would look to a consumer like a normal voice note.
    """
    from gateway.run import GatewayRunner

    runner = GatewayRunner.__new__(GatewayRunner)
    runner.config = GatewayConfig(stt_enabled=True)
    runner._has_setup_skill = lambda: False

    with patch(
        "speech.transcription.transcriber.transcribe_audio",
        return_value={"success": True, "transcript": "   ", "provider": "local"},
    ):
        result, transcripts = await runner._enrich_message_with_transcription(
            "caption",
            ["/tmp/cache/audio/aud_abc123.ogg"],
        )

    assert "empty or inaudible" in result
    assert "[User sent audio:" not in result
    assert transcripts == []


@pytest.mark.asyncio
async def test_each_clip_in_a_batch_keeps_its_transcript_in_order():
    """Several voice notes in one turn keep their transcripts in order without inline markers."""
    from gateway.run import GatewayRunner

    runner = GatewayRunner.__new__(GatewayRunner)
    runner.config = GatewayConfig(stt_enabled=True)
    runner._has_setup_skill = lambda: False

    transcripts_by_path = {
        "/tmp/cache/audio/aud_one.ogg": "first clip",
        "/tmp/cache/audio/aud_two.ogg": "second clip",
    }

    def fake_transcribe(path, *args, **kwargs):
        return {
            "success": True,
            "transcript": transcripts_by_path[path],
            "provider": "local",
        }

    with patch("speech.transcription.transcriber.transcribe_audio", side_effect=fake_transcribe):
        result, transcripts = await runner._enrich_message_with_transcription(
            "",
            list(transcripts_by_path),
        )

    assert result == "first clip\n\nsecond clip"
    assert "[User sent audio:" not in result
    assert transcripts == ["first clip", "second clip"]
