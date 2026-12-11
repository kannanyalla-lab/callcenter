"""Channel-independent handling of an inbound patient message.

Each channel (WhatsApp now; voice and email later) parses its own webhook, then calls
handle_patient_message() or handle_staff_message() with an Outbox that knows how to send on
that channel.
"""

import logging
import re
from dataclasses import dataclass
from datetime import timedelta
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.agent.runner import MessagesClient, run_agent_turn
from app.agent.tools import HandoffRequest
from app.config import get_settings
from app.models import Conversation, MessageLog, Patient, Tenant
from app.safety import emergency_message, is_emergency
from app.timeutil import utcnow

log = logging.getLogger(__name__)

HANDOFF_ACK = "Thanks, I've passed this to our front-desk team. They will reply here shortly."


class Outbox(Protocol):
    def send_text(self, to: str, text: str) -> None: ...


@dataclass
class InboundResult:
    conversation_id: int | None
    replies: list[str]
    handed_off: bool = False
    duplicate: bool = False


def get_or_create_patient(db: Session, tenant: Tenant, phone: str) -> Patient:
    patient = db.scalar(select(Patient).where(Patient.tenant_id == tenant.id, Patient.phone == phone))
    if patient is None:
        patient = Patient(tenant_id=tenant.id, phone=phone)
        db.add(patient)
        db.commit()
    return patient


def current_conversation(db: Session, tenant: Tenant, patient: Patient, channel: str) -> Conversation:
    """The open conversation, or a new one if the last went idle. Handoffs never expire on their own."""
    conv = db.scalar(
        select(Conversation)
        .where(
            Conversation.tenant_id == tenant.id,
            Conversation.patient_id == patient.id,
            Conversation.channel == channel,
            Conversation.status != "closed",
        )
        .order_by(Conversation.id.desc())
    )
    idle = timedelta(hours=get_settings().conversation_idle_hours)
    if conv is not None and conv.status == "active" and utcnow() - conv.last_activity_at > idle:
        conv.status = "closed"
        db.commit()
        conv = None
    if conv is None:
        conv = Conversation(tenant_id=tenant.id, patient_id=patient.id, channel=channel)
        db.add(conv)
        db.commit()
    return conv


def _log(db: Session, conv: Conversation, direction: str, sender: str, text: str, external_id: str | None = None) -> bool:
    """Append to the message log. Returns False if external_id was already processed."""
    db.add(MessageLog(
        tenant_id=conv.tenant_id, conversation_id=conv.id, direction=direction,
        sender=sender, text=text, external_id=external_id,
    ))
    try:
        db.commit()
        return True
    except IntegrityError:
        db.rollback()
        return False


def _staff_alert(tenant: Tenant, conv: Conversation, handoff: HandoffRequest, last_text: str) -> str:
    patient = conv.patient
    who = f"{patient.name} (+{patient.phone})" if patient.name else f"+{patient.phone}"
    head = "URGENT: " if handoff.urgent else ""
    return (
        f"{head}Chat #{conv.id} needs a person.\n"
        f"Patient: {who}\nReason: {handoff.reason}\n"
        f"Summary: {handoff.summary or '-'}\n"
        f"Last message: {last_text[:500]}\n\n"
        f"Reply here with  #{conv.id} your message  to answer the patient, "
        f"or  #{conv.id} done  to hand the chat back to the assistant."
    )


def _send(outbox: Outbox, to: str | None, text: str) -> None:
    if not to:
        return
    try:
        outbox.send_text(to, text)
    except Exception:  # a failed send must not lose the rest of the turn
        log.exception("Send failed to %s", to)


def _start_handoff(db: Session, tenant: Tenant, conv: Conversation, handoff: HandoffRequest, last_text: str, outbox: Outbox) -> None:
    conv.status = "handoff"
    conv.handoff_reason = handoff.reason
    db.commit()
    _log(db, conv, "staff", "system", f"Handed off: {handoff.reason}")
    if tenant.staff_whatsapp:
        _send(outbox, tenant.staff_whatsapp, _staff_alert(tenant, conv, handoff, last_text))
    else:
        log.warning("Tenant %s has no staff_whatsapp; handoff of chat %s only visible in the dashboard", tenant.id, conv.id)


def handle_patient_message(
    db: Session,
    tenant: Tenant,
    channel: str,
    phone: str,
    text: str,
    outbox: Outbox,
    external_id: str | None = None,
    client: MessagesClient | None = None,
) -> InboundResult:
    patient = get_or_create_patient(db, tenant, phone)
    conv = current_conversation(db, tenant, patient, channel)
    if not _log(db, conv, "in", "patient", text, external_id):
        return InboundResult(conv.id, [], duplicate=True)

    replies: list[str] = []

    # Staff own the chat: forward the message to them, the assistant stays quiet.
    if conv.status == "handoff":
        conv.last_activity_at = utcnow()
        db.commit()
        if tenant.staff_whatsapp:
            _send(outbox, tenant.staff_whatsapp, f"Chat #{conv.id} (+{phone}): {text[:1000]}")
        return InboundResult(conv.id, [], handed_off=True)

    emergency = is_emergency(text)
    if emergency:
        msg = emergency_message(tenant.emergency_number, text)
        replies.append(msg)
        _send(outbox, phone, msg)
        _log(db, conv, "out", "system", msg)
        if tenant.staff_whatsapp:
            _send(outbox, tenant.staff_whatsapp,
                  f"URGENT: possible emergency in chat #{conv.id} (+{phone}): {text[:500]}")

    agent = run_agent_turn(db, tenant, conv, text, client=client, staff_notes=_staff_since_agent(db, conv))
    replies.append(agent.text)
    _send(outbox, phone, agent.text)
    _log(db, conv, "out", "agent", agent.text)

    if agent.handoff:
        _start_handoff(db, tenant, conv, agent.handoff, text, outbox)
    return InboundResult(conv.id, replies, handed_off=agent.handoff is not None)


def _staff_since_agent(db: Session, conv: Conversation) -> list[str]:
    """Messages staff sent the patient since the assistant last spoke, so it can pick up the thread."""
    rows = list(db.scalars(
        select(MessageLog).where(MessageLog.conversation_id == conv.id, MessageLog.direction == "out")
        .order_by(MessageLog.id.desc()).limit(20)
    ))
    notes: list[str] = []
    for row in rows:
        if row.sender == "agent":
            break
        if row.sender == "staff":
            notes.append(row.text)
    return list(reversed(notes))


_STAFF_CMD = re.compile(r"^\s*#(\d+)\s+(.+)$", re.DOTALL)


def handle_staff_message(db: Session, tenant: Tenant, text: str, outbox: Outbox, external_id: str | None = None) -> str:
    """Staff write '#<chat> message' to reply to a patient, or '#<chat> done' to hand back to the AI."""
    m = _STAFF_CMD.match(text)
    if not m:
        reply = "To answer a patient, write  #<chat number> your message.  To hand a chat back to the assistant, write  #<chat number> done."
        _send(outbox, tenant.staff_whatsapp, reply)
        return reply
    conv = db.get(Conversation, int(m.group(1)))
    if conv is None or conv.tenant_id != tenant.id:
        reply = f"No chat #{m.group(1)} found."
        _send(outbox, tenant.staff_whatsapp, reply)
        return reply
    body = m.group(2).strip()
    if not _log(db, conv, "staff", "staff", body, external_id):
        return "duplicate"
    if body.lower() in {"done", "resolved", "resume"}:
        conv.status = "active"
        conv.handoff_reason = None
        conv.last_activity_at = utcnow()
        db.commit()
        reply = f"Chat #{conv.id} handed back to the assistant."
        _send(outbox, tenant.staff_whatsapp, reply)
        return reply
    _send(outbox, conv.patient.phone, body)
    _log(db, conv, "out", "staff", body)
    if conv.status != "handoff":
        conv.status = "handoff"
        conv.handoff_reason = "Staff joined the chat"
    conv.last_activity_at = utcnow()
    db.commit()
    return "sent"
