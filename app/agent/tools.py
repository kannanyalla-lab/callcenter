"""Tools the agent can call, and their implementations, bound to one clinic and one patient."""

import json
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.booking import BookingError, BookingProvider
from app.models import Appointment, Conversation, Doctor, Patient, Tenant
from app.timeutil import fmt_local, to_local, to_utc

WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

TOOLS: list[dict[str, Any]] = [
    {
        "name": "list_doctors",
        "description": (
            "List the clinic's doctors with their id, department, languages, consultation fee and "
            "weekly OP timings. Optionally filter by department name (case-insensitive substring)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"department": {"type": "string", "description": "e.g. Cardiology"}},
            "additionalProperties": False,
        },
    },
    {
        "name": "find_slots",
        "description": (
            "Free appointment slots for one doctor between two dates (inclusive, clinic local "
            "time, at most 14 days apart). Returns start times as YYYY-MM-DDTHH:MM."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "doctor_id": {"type": "integer"},
                "from_date": {"type": "string", "description": "YYYY-MM-DD"},
                "to_date": {"type": "string", "description": "YYYY-MM-DD"},
            },
            "required": ["doctor_id", "from_date", "to_date"],
            "additionalProperties": False,
        },
    },
    {
        "name": "book_appointment",
        "description": (
            "Book a slot returned by find_slots. Only call after the patient has confirmed the "
            "doctor, date, time and patient name."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "doctor_id": {"type": "integer"},
                "start_time": {"type": "string", "description": "YYYY-MM-DDTHH:MM, clinic local time"},
                "patient_name": {"type": "string"},
                "reason": {"type": "string", "description": "Short reason for visit, in English"},
            },
            "required": ["doctor_id", "start_time", "patient_name", "reason"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_my_appointments",
        "description": "Upcoming booked appointments for the patient in this chat.",
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "reschedule_appointment",
        "description": "Move one of this patient's appointments to a free slot of the same doctor.",
        "input_schema": {
            "type": "object",
            "properties": {
                "appointment_id": {"type": "integer"},
                "new_start_time": {"type": "string", "description": "YYYY-MM-DDTHH:MM, clinic local time"},
            },
            "required": ["appointment_id", "new_start_time"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cancel_appointment",
        "description": "Cancel one of this patient's appointments, after the patient confirms.",
        "input_schema": {
            "type": "object",
            "properties": {"appointment_id": {"type": "integer"}},
            "required": ["appointment_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "save_patient_details",
        "description": "Remember the patient's name and/or preferred language (ISO code like ml, en, hi).",
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "preferred_language": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "handoff_to_staff",
        "description": (
            "Pass this conversation to a human at the front desk. The AI stops replying in this "
            "chat until staff hand it back. Use for emergencies (urgent=true), requests for a "
            "human, complaints, billing/reports, and anything you cannot answer."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "reason": {"type": "string", "description": "One line, in English"},
                "summary": {"type": "string", "description": "What staff need to know, in English"},
                "urgent": {"type": "boolean"},
            },
            "required": ["reason", "summary", "urgent"],
            "additionalProperties": False,
        },
    },
]


END_CALL_TOOL: dict[str, Any] = {
    "name": "end_call",
    "description": (
        "Hang up, after the caller has what they need and has said goodbye or has nothing else. "
        "Phone calls only."
    ),
    "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
}
VOICE_TOOLS = TOOLS + [END_CALL_TOOL]


@dataclass
class HandoffRequest:
    reason: str
    summary: str
    urgent: bool


@dataclass
class ToolContext:
    db: Session
    tenant: Tenant
    patient: Patient
    conversation: Conversation
    booking: BookingProvider
    handoff: HandoffRequest | None = None
    events: list[str] = field(default_factory=list)  # human-readable audit of actions taken
    # Voice only: whether the call can be transferred live to the front desk right now.
    transfer_available: bool = False
    end_call_requested: bool = False


class ToolInputError(Exception):
    pass


def _parse_date(value: Any, name: str) -> date:
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        raise ToolInputError(f"{name} must be YYYY-MM-DD, got {value!r}") from None


def _parse_local_dt(value: Any, name: str, tz: str) -> datetime:
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        raise ToolInputError(f"{name} must be YYYY-MM-DDTHH:MM, got {value!r}") from None
    return to_utc(dt.replace(tzinfo=None), tz)


def _req_int(inp: dict, key: str) -> int:
    v = inp.get(key)
    if isinstance(v, bool) or not isinstance(v, int):
        raise ToolInputError(f"{key} must be an integer")
    return v


def _req_str(inp: dict, key: str) -> str:
    v = inp.get(key)
    if not isinstance(v, str) or not v.strip():
        raise ToolInputError(f"{key} is required")
    return v.strip()


def _appt_dict(appt: Appointment, tz: str) -> dict:
    return {
        "appointment_id": appt.id,
        "doctor": appt.doctor.name,
        "department": appt.doctor.department,
        "patient_name": appt.patient_name,
        "when": fmt_local(appt.start_at, tz),
        "start_time": to_local(appt.start_at, tz).strftime("%Y-%m-%dT%H:%M"),
        "status": appt.status,
    }


def execute_tool(ctx: ToolContext, name: str, inp: dict) -> str:
    """Run one tool. Returns a JSON string. Raises ToolInputError / BookingError on bad requests."""
    tz = ctx.tenant.timezone

    if name == "list_doctors":
        q = select(Doctor).where(Doctor.tenant_id == ctx.tenant.id, Doctor.active.is_(True))
        doctors = list(ctx.db.scalars(q.order_by(Doctor.department, Doctor.name)))
        dept = (inp.get("department") or "").strip().lower()
        if dept:
            doctors = [d for d in doctors if dept in d.department.lower()]
        out = []
        for d in doctors:
            sessions = sorted(d.availability, key=lambda a: (a.weekday, a.start_time))
            out.append({
                "doctor_id": d.id,
                "name": d.name,
                "department": d.department,
                "qualifications": d.qualifications,
                "languages": d.languages,
                "consultation_fee_inr": d.consultation_fee,
                "op_timings": [
                    f"{WEEKDAYS[a.weekday]} {a.start_time:%H:%M}-{a.end_time:%H:%M}" for a in sessions
                ],
            })
        return json.dumps({"doctors": out}, ensure_ascii=False)

    if name == "find_slots":
        doctor_id = _req_int(inp, "doctor_id")
        f = _parse_date(inp.get("from_date"), "from_date")
        t = _parse_date(inp.get("to_date"), "to_date")
        slots = ctx.booking.find_slots(doctor_id, f, t)
        return json.dumps({
            "doctor_id": doctor_id,
            "free_slots": [to_local(s.start_utc, tz).strftime("%Y-%m-%dT%H:%M (%a)") for s in slots],
            "note": "No free slots in this range." if not slots else "Showing the earliest free slots.",
        })

    if name == "book_appointment":
        doctor_id = _req_int(inp, "doctor_id")
        start = _parse_local_dt(inp.get("start_time"), "start_time", tz)
        patient_name = _req_str(inp, "patient_name")
        appt = ctx.booking.book(
            doctor_id, start, ctx.patient, patient_name, str(inp.get("reason") or ""),
            ctx.conversation.channel,
        )
        ctx.events.append(f"booked appointment {appt.id}")
        return json.dumps({"booked": _appt_dict(appt, tz)}, ensure_ascii=False)

    if name == "list_my_appointments":
        appts = ctx.booking.upcoming_for_patient(ctx.patient)
        return json.dumps({"appointments": [_appt_dict(a, tz) for a in appts]}, ensure_ascii=False)

    if name == "reschedule_appointment":
        appt_id = _req_int(inp, "appointment_id")
        start = _parse_local_dt(inp.get("new_start_time"), "new_start_time", tz)
        appt = ctx.booking.reschedule(appt_id, ctx.patient, start)
        ctx.events.append(f"rescheduled appointment {appt.id}")
        return json.dumps({"rescheduled": _appt_dict(appt, tz)}, ensure_ascii=False)

    if name == "cancel_appointment":
        appt = ctx.booking.cancel(_req_int(inp, "appointment_id"), ctx.patient)
        ctx.events.append(f"cancelled appointment {appt.id}")
        return json.dumps({"cancelled": _appt_dict(appt, tz)}, ensure_ascii=False)

    if name == "save_patient_details":
        if isinstance(inp.get("name"), str) and inp["name"].strip():
            ctx.patient.name = inp["name"].strip()[:200]
        if isinstance(inp.get("preferred_language"), str) and inp["preferred_language"].strip():
            ctx.patient.preferred_language = inp["preferred_language"].strip()[:10]
        ctx.db.commit()
        return json.dumps({"saved": True})

    if name == "handoff_to_staff":
        ctx.handoff = HandoffRequest(
            reason=_req_str(inp, "reason"),
            summary=str(inp.get("summary") or ""),
            urgent=bool(inp.get("urgent")),
        )
        if ctx.conversation.channel == "voice":
            instruction = (
                "Tell the caller, in one sentence, that you are connecting them to the front desk now."
                if ctx.transfer_available
                else "Tell the caller, in one sentence, that you have passed the message on and a staff "
                "member will call them back on this number. Then say goodbye."
            )
        else:
            instruction = "Tell the patient a staff member will reply here shortly. Do not call more tools."
        return json.dumps({"handed_off": True, "instruction": instruction})

    if name == "end_call":
        ctx.end_call_requested = True
        return json.dumps({"ok": True, "instruction": "Say a short goodbye. The call ends after you speak."})

    raise ToolInputError(f"Unknown tool {name}")


def run_tool_safely(ctx: ToolContext, name: str, inp: Any) -> tuple[str, bool]:
    """Returns (content, is_error). Errors go back to the model as tool results, not exceptions."""
    if not isinstance(inp, dict):
        return "Tool input must be a JSON object.", True
    try:
        return execute_tool(ctx, name, inp), False
    except (ToolInputError, BookingError) as e:
        ctx.db.rollback()
        return f"Error: {e}", True
