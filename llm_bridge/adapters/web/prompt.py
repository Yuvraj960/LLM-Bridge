"""Flatten an OpenAI `messages[]` array into one prompt for chat web UIs.

Web UIs accept a single text box, so we serialise the full history (system + previous turns +
current turn) instead of silently dropping everything but the last message (a v1 bug).
"""

from __future__ import annotations

from typing import Any

from llm_bridge.core.models import message_text

ROLE_NAMES = {"user": "User", "assistant": "Assistant", "tool": "Tool result", "function": "Tool result"}


def format_prompt(messages: list[dict[str, Any]]) -> str:
    system = [message_text(m.get("content")) for m in messages if m.get("role") in ("system", "developer")]
    convo = [m for m in messages if m.get("role") not in ("system", "developer")]
    system = [s for s in system if s.strip()]

    if not convo:
        return "\n\n".join(system)
    if not system and len(convo) == 1 and convo[0].get("role") == "user":
        return message_text(convo[0].get("content"))

    sections: list[str] = []
    if system:
        sections.append("[System instructions]\n" + "\n\n".join(system))
    history, last = convo[:-1], convo[-1]
    if history:
        lines = [f"{ROLE_NAMES.get(m.get('role', 'user'), 'User')}: {message_text(m.get('content'))}"
                 for m in history]
        sections.append("[Conversation so far]\n" + "\n\n".join(lines))
    if last.get("role") == "user":
        sections.append("[Current message]\n" + message_text(last.get("content")))
    else:
        sections.append(f"[Last turn by {ROLE_NAMES.get(last.get('role', ''), 'Assistant')}]\n"
                        + message_text(last.get("content")) + "\n\nContinue as the assistant.")
    sections.append("Reply to the current message as the assistant, following the system instructions. "
                    "Do not mention these bracketed section labels.")
    return "\n\n".join(sections)
