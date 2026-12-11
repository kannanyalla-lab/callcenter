"""Platform admin API: set up clinics, doctors and timings; see appointments and chats; let staff
reply. Protected by the X-Admin-Key header. Per-clinic logins come with the clinic console (M3)."""

import hmac
from datetime import date, datetime, time, timedelta

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.channels.whatsapp import WhatsAppOutbox
from app.config import get_settings
from app.conversations import handle_staff_message
from app.db import get_db
from app.models import Appointment, Availability, Call, Conversation, Doctor, MessageLog, Tenant
from app.timeutil import to_local, to_utc


def require_admin(x_admin_key: str = Header(default="")) -> None:
    if not hmac.compare_digest(x_admin_key, get_settings().admin_api_key):
        raise HTTPException(status_code=401, detail="Invalid admin key")


router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])


# -- schemas ----------------------------------------------------------------------------------

class TenantIn(BaseModel):
    name: str
    slug: str = Field(pattern=r"^[a-z0-9-]{2,80}$")
    timezone: str = "Asia/Kolkata"
    languages: list[str] = ["en"]
    knowledge: str = ""
    staff_whatsapp: str | None = None
    emergency_number: str = "108"
    whatsapp_phone_number_id: str | None = None
    whatsapp_access_token: str | None = None
    whatsapp_confirmation_template: str | None = None
    whatsapp_template_language: str = "en"
    voice_numbers: list[str] = []
    staff_phone: str | None = None
    voice_speaker: str = "priya"
    voice_greeting: str | None = None


class TenantPatch(BaseModel):
    name: str | None = None
    timezone: str | None = None
    languages: list[str] | None = None
    knowledge: str | None = None
    staff_whatsapp: str | None = None
    emergency_number: str | None = None
    whatsapp_phone_number_id: str | None = None
    whatsapp_access_token: str | None = None
    whatsapp_confirmation_template: str | None = None
    whatsapp_template_language: str | None = None
    voice_numbers: list[str] | None = None
    staff_phone: str | None = None
    voice_speaker: str | None = None
    voice_greeting: str | None = None
    active: bool | None = None


class SessionIn(BaseModel):
    weekday: int = Field(ge=0, le=6, description="0 = Monday")
    start: time
    end: time


class DoctorIn(BaseModel):
    name: str
    department: str
    qualifications: str = ""
    languages: list[str] = []
    consultation_fee: int | None = None
    slot_minutes: int = Field(default=15, ge=5, le=240)
    sessions: list[SessionIn] = []


class DoctorPatch(BaseModel):
    name: str | None = None
    department: str | None = None
    qualifications: str | None = None
    languages: list[str] | None = None
    consultation_fee: int | None = None
    slot_minutes: int | None = Field(default=None, ge=5, le=240)
    active: bool | None = None
    sessions: list[SessionIn] | None = None


class StaffReplyIn(BaseModel):
    text: str


# -- helpers ----------------------------------------------------------------------------------

def _tenant_out(t: Tenant) -> dict:
    return {
        "id": t.id, "name": t.name, "slug": t.slug, "timezone": t.timezone, "languages": t.languages,
        "knowledge": t.knowledge, "staff_whatsapp": t.staff_whatsapp, "emergency_number": t.emergency_number,
        "whatsapp_phone_number_id": t.whatsapp_phone_number_id,
        "whatsapp_connected": bool(t.whatsapp_phone_number_id and t.whatsapp_access_token),
        "whatsapp_confirmation_template": t.whatsapp_confirmation_template,
        "whatsapp_template_language": t.whatsapp_template_language,
        "voice_numbers": t.voice_numbers, "staff_phone": t.staff_phone,
        "voice_speaker": t.voice_speaker, "voice_greeting": t.voice_greeting,
        "active": t.active,
    }


def _doctor_out(d: Doctor) -> dict:
    return {
        "id": d.id, "name": d.name, "department": d.department, "qualifications": d.qualifications,
        "languages": d.languages, "consultation_fee": d.consultation_fee, "slot_minutes": d.slot_minutes,
        "active": d.active,
        "sessions": [
            {"weekday": a.weekday, "start": a.start_time.strftime("%H:%M"), "end": a.end_time.strftime("%H:%M")}
            for a in sorted(d.availability, key=lambda a: (a.weekday, a.start_time))
        ],
    }


def _get_tenant(db: Session, tenant_id: int) -> Tenant:
    t = db.get(Tenant, tenant_id)
    if t is None:
        raise HTTPException(404, "Tenant not found")
    return t


def _set_sessions(doctor: Doctor, sessions: list[SessionIn]) -> None:
    for s in sessions:
        if s.end <= s.start:
            raise HTTPException(422, f"Session end {s.end} must be after start {s.start}")
    doctor.availability = [Availability(weekday=s.weekday, start_time=s.start, end_time=s.end) for s in sessions]


# -- tenants ----------------------------------------------------------------------------------

@router.post("/tenants", status_code=201)
def create_tenant(body: TenantIn, db: Session = Depends(get_db)) -> dict:
    if db.scalar(select(Tenant).where(Tenant.slug == body.slug)):
        raise HTTPException(409, "Slug already used")
    t = Tenant(**body.model_dump())
    db.add(t)
    db.commit()
    return _tenant_out(t)


@router.get("/tenants")
def list_tenants(db: Session = Depends(get_db)) -> list[dict]:
    return [_tenant_out(t) for t in db.scalars(select(Tenant).order_by(Tenant.id))]


@router.get("/tenants/{tenant_id}")
def get_tenant(tenant_id: int, db: Session = Depends(get_db)) -> dict:
    return _tenant_out(_get_tenant(db, tenant_id))


@router.patch("/tenants/{tenant_id}")
def update_tenant(tenant_id: int, body: TenantPatch, db: Session = Depends(get_db)) -> dict:
    t = _get_tenant(db, tenant_id)
    for k, v in body.model_dump(exclude_unset=True).items():
        setattr(t, k, v)
    db.commit()
    return _tenant_out(t)


# -- doctors ----------------------------------------------------------------------------------

@router.post("/tenants/{tenant_id}/doctors", status_code=201)
def create_doctor(tenant_id: int, body: DoctorIn, db: Session = Depends(get_db)) -> dict:
    _get_tenant(db, tenant_id)
    d = Doctor(tenant_id=tenant_id, **body.model_dump(exclude={"sessions"}))
    _set_sessions(d, body.sessions)
    db.add(d)
    db.commit()
    return _doctor_out(d)


@router.get("/tenants/{tenant_id}/doctors")
def list_doctors(tenant_id: int, db: Session = Depends(get_db)) -> list[dict]:
    _get_tenant(db, tenant_id)
    return [_doctor_out(d) for d in db.scalars(select(Doctor).where(Doctor.tenant_id == tenant_id).order_by(Doctor.id))]


@router.patch("/tenants/{tenant_id}/doctors/{doctor_id}")
def update_doctor(tenant_id: int, doctor_id: int, body: DoctorPatch, db: Session = Depends(get_db)) -> dict:
    d = db.get(Doctor, doctor_id)
    if d is None or d.tenant_id != tenant_id:
        raise HTTPException(404, "Doctor not found")
    data = body.model_dump(exclude_unset=True)
    sessions = data.pop("sessions", None)
    for k, v in data.items():
        setattr(d, k, v)
    if sessions is not None:
        _set_sessions(d, body.sessions or [])
    db.commit()
    return _doctor_out(d)


# -- appointments -----------------------------------------------------------------------------

@router.get("/tenants/{tenant_id}/appointments")
def list_appointments(
    tenant_id: int, from_date: date | None = None, to_date: date | None = None,
    include_cancelled: bool = False, db: Session = Depends(get_db),
) -> list[dict]:
    t = _get_tenant(db, tenant_id)
    q = select(Appointment).where(Appointment.tenant_id == tenant_id)
    if from_date:
        q = q.where(Appointment.start_at >= to_utc(datetime.combine(from_date, time.min), t.timezone))
    if to_date:
        q = q.where(Appointment.start_at < to_utc(datetime.combine(to_date + timedelta(days=1), time.min), t.timezone))
    if not include_cancelled:
        q = q.where(Appointment.status == "booked")
    return [
        {
            "id": a.id, "doctor_id": a.doctor_id, "doctor": a.doctor.name, "department": a.doctor.department,
            "patient_name": a.patient_name, "patient_phone": a.patient.phone,
            "start": to_local(a.start_at, t.timezone).isoformat(), "end": to_local(a.end_at, t.timezone).isoformat(),
            "status": a.status, "channel": a.channel, "reason": a.reason,
        }
        for a in db.scalars(q.order_by(Appointment.start_at))
    ]


# -- conversations ----------------------------------------------------------------------------

@router.get("/tenants/{tenant_id}/conversations")
def list_conversations(tenant_id: int, status: str | None = None, db: Session = Depends(get_db)) -> list[dict]:
    t = _get_tenant(db, tenant_id)
    q = select(Conversation).where(Conversation.tenant_id == tenant_id)
    if status:
        q = q.where(Conversation.status == status)
    return [
        {
            "id": c.id, "channel": c.channel, "status": c.status, "handoff_reason": c.handoff_reason,
            "patient_phone": c.patient.phone, "patient_name": c.patient.name,
            "last_activity": to_local(c.last_activity_at, t.timezone).isoformat(),
        }
        for c in db.scalars(q.order_by(Conversation.last_activity_at.desc()).limit(200))
    ]


@router.get("/tenants/{tenant_id}/calls")
def list_calls(tenant_id: int, db: Session = Depends(get_db)) -> list[dict]:
    t = _get_tenant(db, tenant_id)
    return [
        {
            "id": c.id, "conversation_id": c.conversation_id, "from_phone": c.from_phone, "to_number": c.to_number,
            "outcome": c.outcome, "actions": c.actions, "language": c.language,
            "started": to_local(c.started_at, t.timezone).isoformat(),
            "duration_seconds": int((c.ended_at - c.started_at).total_seconds()) if c.ended_at else None,
        }
        for c in db.scalars(select(Call).where(Call.tenant_id == tenant_id).order_by(Call.id.desc()).limit(200))
    ]


@router.get("/conversations/{conversation_id}/messages")
def conversation_messages(conversation_id: int, db: Session = Depends(get_db)) -> list[dict]:
    c = db.get(Conversation, conversation_id)
    if c is None:
        raise HTTPException(404, "Conversation not found")
    tz = db.get(Tenant, c.tenant_id).timezone
    rows = db.scalars(select(MessageLog).where(MessageLog.conversation_id == c.id).order_by(MessageLog.id))
    return [
        {"direction": m.direction, "sender": m.sender, "text": m.text, "at": to_local(m.created_at, tz).isoformat()}
        for m in rows
    ]


@router.post("/conversations/{conversation_id}/reply")
def staff_reply(conversation_id: int, body: StaffReplyIn, db: Session = Depends(get_db)) -> dict:
    """Send a staff message to the patient (puts the chat in staff hands)."""
    c = db.get(Conversation, conversation_id)
    if c is None:
        raise HTTPException(404, "Conversation not found")
    tenant = db.get(Tenant, c.tenant_id)
    result = handle_staff_message(db, tenant, f"#{c.id} {body.text}", WhatsAppOutbox(tenant))
    return {"result": result}


@router.post("/conversations/{conversation_id}/resume")
def resume(conversation_id: int, db: Session = Depends(get_db)) -> dict:
    """Hand the chat back to the assistant."""
    c = db.get(Conversation, conversation_id)
    if c is None:
        raise HTTPException(404, "Conversation not found")
    tenant = db.get(Tenant, c.tenant_id)
    result = handle_staff_message(db, tenant, f"#{c.id} done", WhatsAppOutbox(tenant))
    return {"result": result}
