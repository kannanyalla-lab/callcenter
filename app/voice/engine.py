"""The phone-call brain: the same tools, booking and rules as WhatsApp, but streamed, so the
caller hears the first words while Claude is still writing the rest.

It knows nothing about LiveKit, so it can be tested with a fake client. app/voice/worker.py
plugs it into the call.
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from typing import Any, Protocol

import anthropic
from sqlalchemy.orm import Session

from app.agent.runner import _block_to_dict, _context_note, _request_kwargs
from app.agent.tools import VOICE_TOOLS, HandoffRequest, ToolContext, run_tool_safely
from app.booking import get_booking_provider
from app.config import get_settings
from app.models import Conversation, MessageLog, Tenant
from app.timeutil import to_local, utcnow

log = logging.getLogger(__name__)

MAX_TOOL_ROUNDS = 6
SORRY = "Sorry, I'm having trouble right now. I'll ask our staff to call you back."


class AsyncMessagesClient(Protocol):
    """The slice of anthropic.AsyncAnthropic().beta.messages we use."""

    def stream(self, **kwargs: Any) -> Any: ...


class VoiceEngine:
    def __init__(
        self,
        db: Session,
        tenant: Tenant,
        conversation: Conversation,
        *,
        transfer_available: bool,
        client: AsyncMessagesClient | None = None,
    ):
        self.db = db
        self.tenant = tenant
        self.conversation = conversation
        self.client = client or anthropic.AsyncAnthropic().beta.messages
        self.ctx = ToolContext(
            db=db, tenant=tenant, patient=conversation.patient, conversation=conversation,
            booking=get_booking_provider(db, tenant), transfer_available=transfer_available,
        )
        self.messages: list[dict] = list(conversation.model_messages)

    # -- state the call worker reads after each turn ---------------------------------------

    @property
    def handoff(self) -> HandoffRequest | None:
        return self.ctx.handoff

    @property
    def end_call_requested(self) -> bool:
        return self.ctx.end_call_requested

    @property
    def events(self) -> list[str]:
        return self.ctx.events

    # -- one caller turn --------------------------------------------------------------------

    def _user_content(self, text: str) -> list[dict]:
        content: list[dict] = []
        if not self.messages:
            content.append({"type": "text", "text": _context_note(self.tenant, self.ctx.patient, self.ctx.booking)})
        now = to_local(utcnow(), self.tenant.timezone).strftime("%a %d %b %Y, %I:%M %p")
        content.append({"type": "text", "text": f"[Caller said, {now}]\n{text}"})
        return content

    async def respond(self, caller_text: str) -> AsyncIterator[str]:
        """Yield the reply as it streams. Tools run between rounds. If the caller interrupts,
        the generator is closed early; whatever was completed is still saved."""
        s = get_settings()
        self.messages.append({"role": "user", "content": self._user_content(caller_text)})
        await self._log("in", "patient", caller_text)
        spoken: list[str] = []
        finished = False
        try:
            for _ in range(MAX_TOOL_ROUNDS):
                kwargs = _request_kwargs(
                    self.tenant, "voice", self.messages, model=s.voice_claude_model,
                    effort=s.voice_claude_effort, tools=VOICE_TOOLS,
                )
                try:
                    async with self.client.stream(**kwargs) as stream:
                        async for text in stream.text_stream:
                            spoken.append(text)
                            yield text
                        final = await stream.get_final_message()
                except anthropic.APIError:
                    log.exception("Claude stream failed (call conversation %s)", self.conversation.id)
                    self.ctx.handoff = self.ctx.handoff or HandoffRequest("AI service error during call", "Please call the patient back.", False)
                    spoken.append(SORRY)
                    yield SORRY
                    break

                blocks = [_block_to_dict(b) for b in final.content]
                self.messages.append({"role": "assistant", "content": blocks})

                if final.stop_reason == "refusal":
                    self.ctx.handoff = self.ctx.handoff or HandoffRequest("AI declined during call", "Please call the patient back.", False)
                    spoken.append(SORRY)
                    yield SORRY
                    break

                tool_uses = [b for b in blocks if b.get("type") == "tool_use"]
                if final.stop_reason == "tool_use" and tool_uses:
                    results = []
                    for tu in tool_uses:
                        out, is_error = await asyncio.to_thread(run_tool_safely, self.ctx, tu["name"], tu.get("input"))
                        r: dict[str, Any] = {"type": "tool_result", "tool_use_id": tu["id"], "content": out}
                        if is_error:
                            r["is_error"] = True
                        results.append(r)
                    self.messages.append({"role": "user", "content": results})
                    # Keep the line alive between rounds; TTS speaks this boundary as a pause.
                    if spoken and not spoken[-1].endswith((" ", "\n")):
                        spoken.append(" ")
                        yield " "
                    continue
                break
            finished = True
        finally:
            said = "".join(spoken).strip()
            if self.messages[-1]["role"] == "user":
                # Interrupted, or stopped after tool results: close the turn with what was said.
                note = said or ("(interrupted)" if not finished else SORRY)
                self.messages.append({"role": "assistant", "content": [{"type": "text", "text": note}]})
            # Synchronous on purpose: this also runs when the call task is being cancelled.
            self._save(said)

    async def _log(self, direction: str, sender: str, text: str) -> None:
        def write() -> None:
            self.db.add(MessageLog(
                tenant_id=self.tenant.id, conversation_id=self.conversation.id,
                direction=direction, sender=sender, text=text,
            ))
            self.db.commit()

        await asyncio.to_thread(write)

    def _save(self, said: str) -> None:
        self.conversation.model_messages = list(self.messages)
        self.conversation.last_activity_at = utcnow()
        if said:
            self.db.add(MessageLog(
                tenant_id=self.tenant.id, conversation_id=self.conversation.id,
                direction="out", sender="agent", text=said,
            ))
        self.db.commit()
