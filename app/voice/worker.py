"""LiveKit voice worker: answers phone calls for every clinic.

Calls arrive from Exotel (or any SIP provider) on a LiveKit SIP trunk; a dispatch rule puts each
call in its own room and sends this worker to it. The number the caller dialled tells us which
clinic it is. Speech in and out is Sarvam (Indian languages); the thinking is app/voice/engine.py.

Run:  python -m app.voice.worker dev      (or: start)
Needs LIVEKIT_URL, LIVEKIT_API_KEY, LIVEKIT_API_SECRET, SARVAM_API_KEY, ANTHROPIC_API_KEY.
"""

import asyncio
import logging
from collections.abc import AsyncIterable

from livekit import api, rtc
from livekit.agents import (
    Agent,
    AgentServer,
    AgentSession,
    ChatContext,
    JobContext,
    JobProcess,
    ModelSettings,
    UserInputTranscribedEvent,
    cli,
    llm,
)
from livekit.plugins import anthropic as lk_anthropic
from livekit.plugins import sarvam, silero

from app.channels.whatsapp import WhatsAppOutbox
from app.config import get_settings
from app.db import create_all, new_session
from app.voice.calls import find_tenant_by_number, finish_call, greeting, start_call
from app.voice.engine import VoiceEngine

log = logging.getLogger("callcenter.voice")

TTS_LANGUAGES = {
    "as-IN", "bn-IN", "en-IN", "gu-IN", "hi-IN", "kn-IN", "ml-IN", "mr-IN", "od-IN", "pa-IN", "ta-IN", "te-IN",
}
NOT_CONFIGURED = (
    "Sorry, this number is not set up yet. Please call the clinic's main number. Thank you."
)


def tts_language(code: str | None) -> str | None:
    """'ml' / 'ml-IN' / 'ml-in' -> 'ml-IN' if Sarvam TTS speaks it."""
    if not code:
        return None
    base = code.split("-")[0].lower()
    if base == "or":
        base = "od"
    cand = f"{base}-IN"
    return cand if cand in TTS_LANGUAGES else None


class Receptionist(Agent):
    """Hands each finished caller turn to VoiceEngine and streams its words to TTS."""

    def __init__(self, engine: VoiceEngine):
        super().__init__(instructions="(handled by VoiceEngine)")
        self.engine = engine

    async def llm_node(
        self, chat_ctx: ChatContext, tools: list[llm.Tool], model_settings: ModelSettings
    ) -> AsyncIterable[str]:
        caller_text = ""
        for item in reversed(chat_ctx.items):
            if getattr(item, "role", None) == "user":
                caller_text = item.text_content or ""
                break
        if not caller_text.strip():
            return
        async for chunk in self.engine.respond(caller_text):
            yield chunk


def prewarm(proc: JobProcess) -> None:
    proc.userdata["vad"] = silero.VAD.load()


server = AgentServer(setup_fnc=prewarm)


@server.rtc_session(agent_name="receptionist")
async def entrypoint(ctx: JobContext) -> None:
    s = get_settings()
    await ctx.connect()
    participant = await ctx.wait_for_participant(kind=rtc.ParticipantKind.PARTICIPANT_KIND_SIP)
    dialled = participant.attributes.get("sip.trunkPhoneNumber", "")
    caller = participant.attributes.get("sip.phoneNumber", "")

    db = new_session()
    tenant = find_tenant_by_number(db, dialled)

    tts = sarvam.TTS(target_language_code="en-IN", model=s.sarvam_tts_model,
                     speaker=(tenant.voice_speaker if tenant else "priya"))
    session = AgentSession(
        stt=sarvam.STTRealtime(language="auto", model=s.sarvam_stt_model, mode=s.sarvam_stt_mode),
        tts=tts,
        vad=ctx.proc.userdata["vad"],
        # Never called: Receptionist.llm_node replaces it. AgentSession needs an LLM to reply.
        llm=lk_anthropic.LLM(model=s.voice_claude_model),
    )

    if tenant is None:
        log.warning("Call to unconfigured number %s", dialled)
        await session.start(Agent(instructions=""), room=ctx.room)
        await session.say(NOT_CONFIGURED, allow_interruptions=False).wait_for_playout()
        await _hang_up(ctx)
        db.close()
        return

    call, conv = start_call(db, tenant, caller, dialled, ctx.room.name)
    engine = VoiceEngine(db, tenant, conv, transfer_available=bool(tenant.staff_phone))
    state = {"language": None, "transferred": False, "acting": False}
    log.info("Call %s for tenant %s from %s", call.id, tenant.id, caller)

    @session.on("user_input_transcribed")
    def _on_transcript(ev: UserInputTranscribedEvent) -> None:
        lang = tts_language(str(ev.language) if ev.language else None)
        if ev.is_final and lang and lang != state["language"]:
            state["language"] = lang
            tts.update_options(target_language_code=lang)

    async def _after_reply() -> None:
        """Runs once the assistant has finished speaking a turn that asked to transfer or hang up."""
        if engine.handoff and tenant.staff_phone and not state["transferred"]:
            state["transferred"] = True
            try:
                await ctx.transfer_sip_participant(participant, tenant.staff_phone)
                return
            except Exception:
                log.exception("Transfer failed on call %s", call.id)
                state["transferred"] = False
                await session.say(
                    "Sorry, I couldn't connect you. A staff member will call you back shortly. Goodbye."
                ).wait_for_playout()
        await _hang_up(ctx)

    @session.on("agent_state_changed")
    def _on_state(ev) -> None:
        if ev.new_state == "listening" and not state["acting"] and (engine.handoff or engine.end_call_requested):
            state["acting"] = True
            asyncio.create_task(_after_reply())

    async def _on_shutdown() -> None:
        try:
            finish_call(
                db, call, events=engine.events, handoff=engine.handoff,
                transferred=state["transferred"], language=state["language"],
                outbox=WhatsAppOutbox(tenant),
            )
        finally:
            db.close()

    ctx.add_shutdown_callback(_on_shutdown)

    await session.start(Receptionist(engine), room=ctx.room)
    await session.say(greeting(tenant))


async def _hang_up(ctx: JobContext) -> None:
    """Deleting the room ends the phone call for everyone in it."""
    try:
        await ctx.api.room.delete_room(api.DeleteRoomRequest(room=ctx.room.name))
    except Exception:
        log.exception("Hang-up failed for room %s", ctx.room.name)
        ctx.shutdown("hang up")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    create_all()
    cli.run_app(server)
