"""One patient turn: send the message to Claude, run the tools it asks for, return its reply.

This is a manual tool loop (not the SDK's beta tool runner) so that handoff can stop the loop,
every action is logged per clinic, and the exact history is stored in the database.
"""

import logging
from dataclasses import dataclass, field
from typing import Any, Protocol

import anthropic
from sqlalchemy.orm import Session

from app.agent.prompts import LANGUAGE_NAMES, build_system_prompt
from app.agent.tools import TOOLS, HandoffRequest, ToolContext, run_tool_safely
from app.booking import get_booking_provider
from app.config import get_settings
from app.models import Conversation, Patient, Tenant
from app.timeutil import fmt_local, to_local, utcnow

log = logging.getLogger(__name__)

MAX_TOOL_ROUNDS = 8

FALLBACK_REPLY = (
    "Sorry, I couldn't complete that just now. I've asked our front-desk team to help you; "
    "they will reply here shortly."
)


class MessagesClient(Protocol):
    """The slice of anthropic.Anthropic().beta.messages we use (lets tests pass a fake)."""

    def create(self, **kwargs: Any) -> Any: ...


@dataclass
class AgentReply:
    text: str
    handoff: HandoffRequest | None = None
    events: list[str] = field(default_factory=list)


_client: anthropic.Anthropic | None = None


def default_messages_client() -> MessagesClient:
    global _client
    if _client is None:
        _client = anthropic.Anthropic()
    return _client.beta.messages


def _context_note(tenant: Tenant, patient: Patient, booking) -> str:
    """Facts about this patient, given once at the start of a conversation."""
    lines = [f"Patient's WhatsApp/phone number: +{patient.phone}"]
    if patient.name:
        lines.append(f"Name on file: {patient.name}")
    if patient.preferred_language:
        lang = LANGUAGE_NAMES.get(patient.preferred_language, patient.preferred_language)
        lines.append(f"Preferred language on file: {lang}")
    upcoming = booking.upcoming_for_patient(patient)
    if upcoming:
        lines.append("Upcoming appointments:")
        for a in upcoming[:5]:
            lines.append(
                f"- #{a.id} {fmt_local(a.start_at, tenant.timezone)} with {a.doctor.name} "
                f"({a.doctor.department}) for {a.patient_name}"
            )
    return "[Patient context]\n" + "\n".join(lines)


def _block_to_dict(block: Any) -> dict:
    """Serialize a response content block so it can be stored and sent back unchanged."""
    if isinstance(block, dict):
        return block
    return block.model_dump(mode="json", exclude_none=True)


def _request_kwargs(
    tenant: Tenant, channel: str, messages: list[dict], *, model: str | None = None,
    effort: str | None = None, tools: list[dict] | None = None,
) -> dict:
    s = get_settings()
    kwargs: dict[str, Any] = {
        "model": model or s.claude_model,
        "max_tokens": s.claude_max_tokens,
        "system": build_system_prompt(tenant, channel),
        "tools": tools if tools is not None else TOOLS,
        "messages": messages,
        "output_config": {"effort": effort or s.claude_effort},
        # Caches system prompt + tools + earlier turns across the conversation.
        "cache_control": {"type": "ephemeral"},
    }
    if s.claude_fallbacks:
        kwargs["betas"] = ["server-side-fallback-2026-07-01"]
        kwargs["fallbacks"] = "default"
    return kwargs


def run_agent_turn(
    db: Session,
    tenant: Tenant,
    conversation: Conversation,
    user_text: str,
    client: MessagesClient | None = None,
    staff_notes: list[str] | None = None,
) -> AgentReply:
    client = client or default_messages_client()
    patient = conversation.patient
    booking = get_booking_provider(db, tenant)
    ctx = ToolContext(db=db, tenant=tenant, patient=patient, conversation=conversation, booking=booking)

    received = to_local(utcnow(), tenant.timezone).strftime("%a %d %b %Y, %I:%M %p")
    content: list[dict] = []
    if not conversation.model_messages:
        content.append({"type": "text", "text": _context_note(tenant, patient, booking)})
    if staff_notes:
        joined = "\n".join(f"- {n}" for n in staff_notes)
        content.append({"type": "text", "text": f"[A staff member handled this chat for a while and sent the patient:]\n{joined}"})
    content.append({"type": "text", "text": f"[Received {received}]\n{user_text}"})

    # Work on a copy; persist only complete turns so a crash never leaves a dangling tool_use.
    messages: list[dict] = list(conversation.model_messages) + [{"role": "user", "content": content}]

    reply_text = ""
    for _ in range(MAX_TOOL_ROUNDS):
        try:
            response = client.create(**_request_kwargs(tenant, conversation.channel, messages))
        except anthropic.APIError:
            log.exception("Claude request failed (tenant=%s conversation=%s)", tenant.id, conversation.id)
            ctx.handoff = ctx.handoff or HandoffRequest("AI service error", "The AI could not answer; please reply to the patient.", False)
            return AgentReply(FALLBACK_REPLY, ctx.handoff, ctx.events)

        blocks = [_block_to_dict(b) for b in response.content]
        messages.append({"role": "assistant", "content": blocks})

        if response.stop_reason == "refusal":
            log.warning("Refusal (tenant=%s conversation=%s)", tenant.id, conversation.id)
            ctx.handoff = ctx.handoff or HandoffRequest("AI declined to answer", "Please review this chat.", False)
            reply_text = FALLBACK_REPLY
            break

        texts = [b["text"] for b in blocks if b.get("type") == "text" and b.get("text", "").strip()]
        tool_uses = [b for b in blocks if b.get("type") == "tool_use"]

        if response.stop_reason == "tool_use" and tool_uses:
            results = []
            for tu in tool_uses:
                out, is_error = run_tool_safely(ctx, tu["name"], tu.get("input"))
                result: dict[str, Any] = {"type": "tool_result", "tool_use_id": tu["id"], "content": out}
                if is_error:
                    result["is_error"] = True
                results.append(result)
            messages.append({"role": "user", "content": results})
            continue

        reply_text = "\n\n".join(texts).strip()
        if response.stop_reason == "max_tokens" and not reply_text:
            reply_text = FALLBACK_REPLY
        break
    else:
        log.warning("Tool loop limit hit (tenant=%s conversation=%s)", tenant.id, conversation.id)
        ctx.handoff = ctx.handoff or HandoffRequest("Agent loop limit", "Please review this chat.", False)
        reply_text = FALLBACK_REPLY

    if not reply_text:
        reply_text = FALLBACK_REPLY
        ctx.handoff = ctx.handoff or HandoffRequest("Empty AI reply", "Please review this chat.", False)

    # A history that ends on tool results must not be replayed as-is; close it with the reply.
    if messages[-1]["role"] == "user":
        messages.append({"role": "assistant", "content": [{"type": "text", "text": reply_text}]})

    conversation.model_messages = messages
    conversation.last_activity_at = utcnow()
    db.commit()
    return AgentReply(reply_text, ctx.handoff, ctx.events)
