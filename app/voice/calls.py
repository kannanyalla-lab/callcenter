"""Call bookkeeping that doesn't depend on LiveKit: which clinic a number belongs to, starting
and finishing a call, and what happens after it (WhatsApp confirmation, staff alert)."""

import logging
import re
import secrets

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agent.tools import HandoffRequest
from app.booking import get_booking_provider
from app.conversations import get_or_create_patient
from app.models import Call, Conversation, MessageLog, Tenant
from app.timeutil import fmt_local, utcnow

log = logging.getLogger(__name__)

# Spoken in the clinic's first language would be nicer; English + Malayalam/Hindi cue keeps
# callers oriented until the assistant hears which language they use.
DEFAULT_GREETING = (
    "Namaskaram, thank you for calling {name}. I'm the clinic's AI assistant, and this call may be "
    "recorded. How can I help you? You can speak in any language."
)


def digits(number: str | None) -> str:
    """'+91 98470-12345' / 'sip:+919847012345@host' -> '919847012345'."""
    if not number:
        return ""
    number = number.split("@")[0]
    return re.sub(r"\D", "", number)


def find_tenant_by_number(db: Session, dialed: str) -> Tenant | None:
    want = digits(dialed)
    if not want:
        return None
    for t in db.scalars(select(Tenant).where(Tenant.active.is_(True))):
        numbers = {digits(n) for n in (t.voice_numbers or [])}
        # Indian providers sometimes drop the 91 or add a leading 0.
        short = want.lstrip("0")
        if want in numbers or (len(short) >= 8 and any(n.endswith(short) or short.endswith(n) for n in numbers if len(n) >= 8)):
            return t
    return None


def greeting(tenant: Tenant) -> str:
    return tenant.voice_greeting or DEFAULT_GREETING.format(name=tenant.name)


def start_call(db: Session, tenant: Tenant, from_phone: str, to_number: str, room: str) -> tuple[Call, Conversation]:
    caller = digits(from_phone)
    # A withheld number must never share a patient record (and its appointments) with others.
    patient = get_or_create_patient(db, tenant, caller or f"anon{secrets.token_hex(6)}")
    conv = Conversation(tenant_id=tenant.id, patient_id=patient.id, channel="voice")
    db.add(conv)
    db.flush()
    call = Call(
        tenant_id=tenant.id, conversation_id=conv.id, from_phone=digits(from_phone),
        to_number=digits(to_number), room=room,
    )
    db.add(call)
    db.commit()
    return call, conv


def staff_alert_for_call(tenant: Tenant, call: Call, conv: Conversation, handoff: HandoffRequest) -> str:
    patient = conv.patient
    who = f"{patient.name} (+{patient.phone})" if patient.name else f"+{patient.phone}"
    head = "URGENT: " if handoff.urgent else ""
    return (
        f"{head}Please call back: phone call from {who}.\n"
        f"Reason: {handoff.reason}\nSummary: {handoff.summary or '-'}\n"
        f"(Call #{call.id}, transcript in the dashboard.)"
    )


def confirmation_text(db: Session, tenant: Tenant, conv: Conversation) -> str | None:
    """One-line summary of the caller's upcoming appointments, for the WhatsApp template."""
    upcoming = get_booking_provider(db, tenant).upcoming_for_patient(conv.patient)
    if not upcoming:
        return None
    parts = [
        f"{a.patient_name} with {a.doctor.name} ({a.doctor.department}) on {fmt_local(a.start_at, tenant.timezone)}"
        for a in upcoming[:3]
    ]
    return "; ".join(parts)


def finish_call(
    db: Session,
    call: Call,
    *,
    events: list[str],
    handoff: HandoffRequest | None,
    transferred: bool,
    language: str | None,
    outbox,
) -> Call:
    """Record the outcome and send follow-ups. Safe to call once per call."""
    if call.ended_at is not None:
        return call
    tenant = db.get(Tenant, call.tenant_id)
    conv = db.get(Conversation, call.conversation_id)

    call.ended_at = utcnow()
    call.actions = list(events)
    call.language = language
    if transferred:
        call.outcome = "transferred"
    elif handoff:
        call.outcome = "message_taken"
    else:
        call.outcome = "answered"
    conv.status = "handoff" if handoff and not transferred else "closed"
    if handoff:
        conv.handoff_reason = handoff.reason
    db.commit()

    # Booking changes: confirm on WhatsApp with the clinic's approved template.
    changed = any(e.startswith(("booked", "rescheduled", "cancelled")) for e in events)
    if changed and tenant.whatsapp_confirmation_template and call.from_phone:
        text = confirmation_text(db, tenant, conv) or "Your appointment has been cancelled."
        try:
            outbox.send_template(call.from_phone, tenant.whatsapp_confirmation_template,
                                 tenant.whatsapp_template_language, [text])
            db.add(MessageLog(tenant_id=tenant.id, conversation_id=conv.id, direction="out",
                              sender="system", text=f"WhatsApp confirmation sent: {text}"))
            db.commit()
        except Exception:
            log.exception("Confirmation template failed for call %s", call.id)

    # Handed off but not transferred: staff need to call back.
    if handoff and not transferred and tenant.staff_whatsapp:
        try:
            outbox.send_text(tenant.staff_whatsapp, staff_alert_for_call(tenant, call, conv, handoff))
        except Exception:
            log.exception("Staff alert failed for call %s", call.id)
    return call
