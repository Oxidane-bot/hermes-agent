"""Telegram clarify replies through the native adapter and gateway intercept."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from approval import clarify_gateway
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.session import SessionSource
from plugins.platforms.telegram.adapter import TelegramAdapter


SESSION = "agent:main:telegram:group:-100"
CHAT_ID = -100
PROMPT_ID = 42


def _message(*, text=None, caption=None, sender=111, reply_to=None, voice=None, audio=None, message_id=100):
    return SimpleNamespace(
        message_id=message_id, text=text, caption=caption, date=None,
        chat=SimpleNamespace(id=CHAT_ID, type="supergroup", title="Test", is_forum=False),
        from_user=SimpleNamespace(id=sender, full_name="Test User", is_bot=False),
        reply_to_message=_message(text="Pick one", message_id=reply_to) if reply_to else None,
        voice=voice, audio=audio, sticker=None, photo=None, video=None, document=None,
    )


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    monkeypatch.setattr("gateway.platforms.base.AUDIO_CACHE_DIR", tmp_path / "audio")
    config = PlatformConfig(enabled=True, token="test")
    adapter = TelegramAdapter(config)
    adapter._is_user_authorized_from_message = lambda _message: True
    adapter._should_process_message = lambda _message: True
    adapter._bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(
        chat_id=CHAT_ID, message_id=PROMPT_ID, message_thread_id=None,
    )))

    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(platforms={Platform.TELEGRAM: config})
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner._session_key_for_source = lambda _source: SESSION

    async def admit(event):
        return event, event.source, False

    runner._hm_admit_event = admit
    runner._hm_estop_gate = lambda *_args: None
    runner._hm_authority_admission = AsyncMock(return_value=(True, "follow-up"))
    adapter.handle_message = AsyncMock(side_effect=runner._handle_message)
    yield runner, adapter
    clarify_gateway.clear_session(SESSION)


async def _send_choice_prompt(adapter, *, multi=False):
    prompt = clarify_gateway.register("choice", SESSION, "Pick one", ["Alpha", "Beta"], multi_select=multi,
                                     authority={"requester_id": "111", "approvers": []})
    assert (await adapter.send_clarify(str(CHAT_ID), prompt.question, prompt.choices, "choice", SESSION)).success
    return prompt


@pytest.mark.asyncio
@pytest.mark.parametrize(("caption", "oversized", "transcript", "answer", "follow_up"), [
    pytest.param("  caption answer  ", False, "spoken answer", "caption answer", False, id="caption-wins"),
    pytest.param("caption answer", True, None, "caption answer", False, id="caption-with-media-note"),
    pytest.param(None, False, "spoken answer", "spoken answer", False, id="textless-stt"),
    pytest.param(None, False, None, None, False, id="textless-stt-failed"),
    pytest.param(None, True, None, None, True, id="media-note-is-not-an-answer"),
    pytest.param("/status", False, "spoken answer", None, True, id="slash-caption"),
])
async def test_voice_clarify_uses_only_caption_or_successful_stt(gateway, caption, oversized, transcript, answer, follow_up):
    runner, adapter = gateway
    runner._enrich_message_with_transcription = AsyncMock(return_value=(
        "[Generated transcription context]", [transcript] if transcript else [],
    ))
    prompt = clarify_gateway.register("voice", SESSION, "What should I use?", None,
                                     authority={"requester_id": "111", "approvers": []})
    file = SimpleNamespace(file_path="voice.ogg", download_as_bytearray=AsyncMock(return_value=bytearray(b"OggS")))
    voice = SimpleNamespace(file_size=10**9 if oversized else 4, get_file=AsyncMock(return_value=file))
    msg = _message(caption=caption, voice=voice)

    await adapter._handle_media_message(SimpleNamespace(message=msg, update_id=1), None)

    adapter.handle_message.assert_awaited_once()
    assert prompt.response == answer
    assert (clarify_gateway.get_pending("voice") is prompt) is (answer is None)
    assert runner._hm_authority_admission.await_count == int(follow_up)
    assert runner._enrich_message_with_transcription.await_count == int(not caption and not oversized)


@pytest.mark.asyncio
async def test_ordinary_audio_is_not_transcribed_for_clarify(gateway):
    runner, adapter = gateway
    runner._enrich_message_with_transcription = AsyncMock()
    prompt = clarify_gateway.register("voice", SESSION, "What should I use?", None)
    file = SimpleNamespace(file_path="audio.mp3", download_as_bytearray=AsyncMock(return_value=bytearray(b"audio")))
    msg = _message(audio=SimpleNamespace(file_size=5, get_file=AsyncMock(return_value=file)))

    await adapter._handle_media_message(SimpleNamespace(message=msg, update_id=1), None)

    assert clarify_gateway.get_pending("voice") is prompt
    runner._enrich_message_with_transcription.assert_not_awaited()
    runner._hm_authority_admission.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(("text", "reply_to", "sender", "multi", "answer", "follow_up"), [
    pytest.param("custom answer", PROMPT_ID, 111, False, "custom answer", False, id="bound-custom"),
    pytest.param("custom answer", None, 111, False, clarify_gateway.CANCELLED, True, id="unbound-prose"),
    pytest.param("custom answer", 41, 111, False, clarify_gateway.CANCELLED, True, id="stale-reply"),
    pytest.param("custom answer", PROMPT_ID, 222, False, None, True, id="other-requester"),
    pytest.param("custom answer", PROMPT_ID, 111, True, clarify_gateway.CANCELLED, True, id="multi-prose"),
    pytest.param("2", None, 111, False, "Beta", False, id="number"),
    pytest.param("alpha", None, 111, False, "Alpha", False, id="label"),
    pytest.param("3", PROMPT_ID, 111, False, None, False, id="invalid-number"),
    pytest.param("1,2", PROMPT_ID, 111, True, '["Alpha", "Beta"]', False, id="multi-select"),
])
async def test_custom_choice_answer_requires_current_telegram_prompt(gateway, text, reply_to, sender, multi, answer, follow_up):
    runner, adapter = gateway
    prompt = await _send_choice_prompt(adapter, multi=multi)
    msg = _message(text=text, sender=sender, reply_to=reply_to)
    event = await adapter._build_triggered_event(msg, SimpleNamespace(update_id=1), MessageType.TEXT)

    assert await runner._handle_message(event) == ("follow-up" if follow_up else "")

    assert prompt.response == answer
    assert (clarify_gateway.get_pending("choice") is prompt) is (answer is None)


@pytest.mark.asyncio
async def test_bound_reply_does_not_consume_unbound_text_merged_into_its_batch(gateway):
    runner, adapter = gateway
    prompt = await _send_choice_prompt(adapter)
    adapter._flush_text_batch = AsyncMock()
    for index, msg in enumerate((_message(text="custom answer", reply_to=PROMPT_ID),
                                 _message(text="start another task too", message_id=101)), start=1):
        event = await adapter._build_triggered_event(msg, SimpleNamespace(update_id=index), MessageType.TEXT)
        adapter._enqueue_text_event(event)
    await adapter._flush_text_batch_now(adapter._text_batch_key(event))

    assert prompt.response == clarify_gateway.CANCELLED
    runner._hm_authority_admission.assert_awaited_once()
    routed = runner._hm_authority_admission.await_args.args[0]
    assert routed.text == "custom answer\nstart another task too"


@pytest.mark.asyncio
async def test_bound_voice_caption_can_be_a_custom_choice_answer(gateway):
    runner, adapter = gateway
    prompt = await _send_choice_prompt(adapter)
    msg = _message(caption="custom answer", reply_to=PROMPT_ID, voice=SimpleNamespace(file_size=10**9))

    await adapter._handle_media_message(SimpleNamespace(message=msg, update_id=1), None)

    assert prompt.response == "custom answer"
    runner._hm_authority_admission.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("choices", [False, True])
async def test_voice_clarify_preserves_the_paired_authored_comment(gateway, choices):
    runner, adapter = gateway
    prompt = (await _send_choice_prompt(adapter) if choices else
              clarify_gateway.register("voice", SESSION, "What should I use?", None))
    adapter._flush_text_batch = AsyncMock()
    text = await adapter._build_triggered_event(
        _message(text="Use the second recording"), SimpleNamespace(update_id=1), MessageType.TEXT,
    )
    adapter._enqueue_text_event(text)
    msg = _message(caption="Alpha" if choices else None, reply_to=PROMPT_ID if choices else None,
                   voice=SimpleNamespace(file_size=10**9), message_id=101)

    await adapter._handle_media_message(SimpleNamespace(message=msg, update_id=2), None)

    assert "Use the second recording" in adapter.handle_message.await_args.args[0].text
    if choices:
        assert prompt.response == clarify_gateway.CANCELLED
        runner._hm_authority_admission.assert_awaited_once()
    else:
        assert prompt.response == "Use the second recording"
        runner._hm_authority_admission.assert_not_awaited()


@pytest.mark.asyncio
async def test_other_platform_keeps_prose_routing_even_with_reply_anchor(gateway):
    runner, _ = gateway
    prompt = clarify_gateway.register("choice", SESSION, "Pick one", ["Alpha", "Beta"])
    source = SessionSource(platform=Platform.SLACK, chat_id="C1", user_id="U1", chat_type="group")
    event = MessageEvent(text="custom answer", source=source, reply_to_message_id=str(PROMPT_ID))

    assert await runner._handle_message(event) == "follow-up"
    assert prompt.response == clarify_gateway.CANCELLED
