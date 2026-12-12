"""Bind a Telegram clarify prompt to the message that carries its buttons.

A ``cl:<id>:<idx>`` callback is accepted only from the exact ``(chat_id, message_id)`` the clarify was
rendered on. A native text reply must match that message and its session before it can supply a
custom choice. Chat-level authorization alone does not establish which prompt the user answered.
"""

from __future__ import annotations

import contextlib
import dataclasses
import html
import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)

# Keep the authored text and original dispatch together so we can recognize a merged reply.
CLARIFY_TEXT_ATTR = "_telegram_clarify_text"


def _ident(value: Any) -> Optional[str]:
    """Normalize a Telegram id (int on the wire, str in state) for comparison."""
    return None if value is None else str(value)


@dataclasses.dataclass(frozen=True)
class ClarifyPrompt:
    """A pending clarify's session key plus the identity of the message that rendered its buttons.
    ``thread_id`` is for the audit line only: the message implies it, and Telegram omits it for a
    forum's General topic, so gating on it would only add false rejects."""

    session_key: str
    chat_id: Optional[str] = None
    message_id: Optional[str] = None
    thread_id: Optional[str] = None

    @classmethod
    def from_sent(cls, session_key: str, msg: Any) -> ClarifyPrompt:
        return cls(session_key, _ident(getattr(msg, "chat_id", None)), _ident(getattr(msg, "message_id", None)),
                   _ident(getattr(msg, "message_thread_id", None)))

    def reply_text(self, event: Any, session_key: str) -> Optional[str]:
        """Authored text from a native reply to this card in its session and chat."""
        replied = getattr(event.raw_message, "reply_to_message", None)
        reply_to = _ident(getattr(replied, "message_id", None))
        if self.message_id is None or (self.session_key, self.chat_id, self.message_id) != (
            session_key, event.source.chat_id, reply_to,
        ):
            return None
        text, dispatched = getattr(event, CLARIFY_TEXT_ATTR, (None, None))
        # A merged batch may contain separately authored messages that need normal routing.
        return text if event.text == dispatched else None


def build_clarify_prompt(
    adapter: Any, question: str, choices: Optional[list], clarify_id: str, session_key: str,
):
    """Build the prompt and bind its identity when Telegram confirms the send."""
    from plugins.platforms.telegram.adapter import InlineKeyboardButton, InlineKeyboardMarkup, t
    from plugins.platforms.telegram.telegram_clarify_multi import multi_prompt_extras

    text = f"❓ {html.escape(question)}"
    keyboard = None
    if choices:
        # Full option text in the body (mobile truncates button labels); buttons keep numeric labels.
        text += "\n\n" + "\n".join(f"{i + 1}. {html.escape(str(c))}" for i, c in enumerate(choices))
        if multi := multi_prompt_extras(adapter, clarify_id, len(choices)):
            text, keyboard = text + multi[0], multi[1]
        else:
            # Telegram caps callback_data at 64 bytes; keep "cl:<id>:<idx>" short.
            rows = [[InlineKeyboardButton(str(idx + 1), callback_data=f"cl:{clarify_id}:{idx}")] for idx in range(len(choices))]
            rows.append([InlineKeyboardButton(t("platform.telegram.prompt.other"), callback_data=f"cl:{clarify_id}:other")])
            keyboard = InlineKeyboardMarkup(rows)
    return text, keyboard, lambda msg: adapter._clarify_state.__setitem__(clarify_id, ClarifyPrompt.from_sent(session_key, msg))


async def tap_matches_prompt(query: Any, clarify_id: str, prompt: ClarifyPrompt, denial: str) -> bool:
    """True when the tap came from the prompt's own message; otherwise answer ``denial`` and fail closed."""
    if prompt.message_id is None:
        # Only a Bot API send result can leave no message id (no caller input reaches this): resolve
        # rather than strand the prompt.
        logger.warning("Telegram clarify callback unverifiable: no prompt message bound (id=%s)", clarify_id)
        return True
    message = getattr(query, "message", None)
    got_chat, got_msg = _ident(getattr(message, "chat_id", None)), _ident(getattr(message, "message_id", None))
    if (got_chat, got_msg) == (prompt.chat_id, prompt.message_id):
        return True
    logger.warning(
        "Telegram clarify callback rejected: prompt binding mismatch (id=%s, expected chat=%s message=%s thread=%s, "
        "got chat=%s message=%s thread=%s, callback_query=%s, caller_id=%s)", clarify_id, prompt.chat_id,
        prompt.message_id, prompt.thread_id, got_chat, got_msg, _ident(getattr(message, "message_thread_id", None)),
        getattr(query, "id", None), _ident(getattr(getattr(query, "from_user", None), "id", None)))
    with contextlib.suppress(Exception):
        await query.answer(text=denial)
    return False


def log_resolved(query: Any, clarify_id: str, prompt: ClarifyPrompt, choice: str, user_display: str) -> None:
    """Audit line for a resolved clarify: which caller, which callback query, which prompt message."""
    logger.info(
        "Telegram clarify button resolved (id=%s, choice_len=%d, caller_id=%s, callback_query=%s, chat=%s, message=%s)",
        clarify_id, len(choice), _ident(getattr(getattr(query, "from_user", None), "id", None)),
        getattr(query, "id", None), prompt.chat_id, prompt.message_id)
    logger.debug("Telegram clarify choice text (id=%s, user=%s): %.100r", clarify_id, user_display, choice)
