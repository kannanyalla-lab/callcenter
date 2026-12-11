"""Database tables. Every clinic-owned row carries tenant_id so clinics never see each other's data.

All datetimes are stored as naive UTC. Convert with app.timeutil when talking to people.
"""

from datetime import datetime, time

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    Index,
    Time,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base
from app.timeutil import utcnow


class Tenant(Base):
    """One customer: a clinic, hospital or hospital group."""

    __tablename__ = "tenants"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    slug: Mapped[str] = mapped_column(String(80), unique=True)
    timezone: Mapped[str] = mapped_column(String(64), default="Asia/Kolkata")
    # Languages the agent should offer, e.g. ["ml", "en", "hi"]. It always answers in the patient's language.
    languages: Mapped[list] = mapped_column(JSON, default=lambda: ["en"])
    # Free text the clinic maintains: address, timings, fees, insurance, documents to bring, policies.
    knowledge: Mapped[str] = mapped_column(Text, default="")
    # Front-desk WhatsApp number (E.164 without +) that receives handoffs.
    staff_whatsapp: Mapped[str | None] = mapped_column(String(20))
    emergency_number: Mapped[str] = mapped_column(String(20), default="108")
    # WhatsApp Cloud API: phone_number_id identifies which clinic an inbound message is for.
    whatsapp_phone_number_id: Mapped[str | None] = mapped_column(String(40), unique=True)
    whatsapp_access_token: Mapped[str | None] = mapped_column(Text)
    # Approved WhatsApp template used to confirm bookings made on a call (the caller usually
    # hasn't messaged the clinic, so free-form text would not be delivered). One body
    # parameter: the confirmation text. Empty = no confirmation.
    whatsapp_confirmation_template: Mapped[str | None] = mapped_column(String(100))
    whatsapp_template_language: Mapped[str] = mapped_column(String(10), default="en")
    # Voice: the clinic's phone numbers (E.164 without +) that ring the assistant.
    voice_numbers: Mapped[list] = mapped_column(JSON, default=list)
    # Front-desk number calls are transferred to (E.164 with +, or a sip: URI).
    staff_phone: Mapped[str | None] = mapped_column(String(100))
    # Sarvam voice for this clinic, and an optional custom greeting (default is built in).
    voice_speaker: Mapped[str] = mapped_column(String(40), default="priya")
    voice_greeting: Mapped[str | None] = mapped_column(Text)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    doctors: Mapped[list["Doctor"]] = relationship(back_populates="tenant")


class Doctor(Base):
    __tablename__ = "doctors"

    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    department: Mapped[str] = mapped_column(String(120))
    qualifications: Mapped[str] = mapped_column(String(200), default="")
    languages: Mapped[list] = mapped_column(JSON, default=list)
    consultation_fee: Mapped[int | None] = mapped_column(Integer)  # rupees
    slot_minutes: Mapped[int] = mapped_column(Integer, default=15)
    active: Mapped[bool] = mapped_column(Boolean, default=True)

    tenant: Mapped[Tenant] = relationship(back_populates="doctors")
    availability: Mapped[list["Availability"]] = relationship(
        back_populates="doctor", cascade="all, delete-orphan"
    )


class Availability(Base):
    """A weekly OP session, in the clinic's local time. weekday: 0 = Monday."""

    __tablename__ = "availability"

    id: Mapped[int] = mapped_column(primary_key=True)
    doctor_id: Mapped[int] = mapped_column(ForeignKey("doctors.id"), index=True)
    weekday: Mapped[int] = mapped_column(Integer)
    start_time: Mapped[time] = mapped_column(Time)
    end_time: Mapped[time] = mapped_column(Time)

    doctor: Mapped[Doctor] = relationship(back_populates="availability")


class Patient(Base):
    __tablename__ = "patients"
    __table_args__ = (UniqueConstraint("tenant_id", "phone"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), index=True)
    phone: Mapped[str] = mapped_column(String(20))  # E.164 without +
    name: Mapped[str | None] = mapped_column(String(200))
    preferred_language: Mapped[str | None] = mapped_column(String(10))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Appointment(Base):
    __tablename__ = "appointments"
    __table_args__ = (
        # A doctor's slot can hold only one live booking, even if two patients race for it.
        Index(
            "uq_live_slot",
            "doctor_id",
            "start_at",
            unique=True,
            postgresql_where=text("status = 'booked'"),
            sqlite_where=text("status = 'booked'"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), index=True)
    doctor_id: Mapped[int] = mapped_column(ForeignKey("doctors.id"), index=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"), index=True)
    patient_name: Mapped[str] = mapped_column(String(200))
    start_at: Mapped[datetime] = mapped_column(DateTime, index=True)  # UTC
    end_at: Mapped[datetime] = mapped_column(DateTime)  # UTC
    status: Mapped[str] = mapped_column(String(20), default="booked")  # booked | cancelled
    channel: Mapped[str] = mapped_column(String(20), default="whatsapp")
    reason: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    doctor: Mapped[Doctor] = relationship()
    patient: Mapped[Patient] = relationship()


class Conversation(Base):
    """One thread with a patient on one channel.

    model_messages is the exact Messages API history (content blocks included) and is only ever
    appended to, so thinking blocks stay valid. A conversation idle for too long is closed and a
    new one starts with a fresh history.
    """

    __tablename__ = "conversations"

    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), index=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"), index=True)
    channel: Mapped[str] = mapped_column(String(20))  # whatsapp | voice | email | dev
    status: Mapped[str] = mapped_column(String(20), default="active")  # active | handoff | closed
    handoff_reason: Mapped[str | None] = mapped_column(Text)
    model_messages: Mapped[list] = mapped_column(JSON, default=list)
    last_activity_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    patient: Mapped[Patient] = relationship()


class Call(Base):
    """One phone call. Its transcript lives in the message log of its conversation."""

    __tablename__ = "calls"

    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), index=True)
    conversation_id: Mapped[int] = mapped_column(ForeignKey("conversations.id"), index=True)
    direction: Mapped[str] = mapped_column(String(10), default="inbound")
    from_phone: Mapped[str] = mapped_column(String(20))
    to_number: Mapped[str] = mapped_column(String(20))
    room: Mapped[str] = mapped_column(String(200))
    language: Mapped[str | None] = mapped_column(String(10))  # last detected, BCP-47 e.g. ml-IN
    # answered | transferred | message_taken | ended
    outcome: Mapped[str] = mapped_column(String(20), default="answered")
    actions: Mapped[list] = mapped_column(JSON, default=list)  # e.g. ["booked appointment 12"]
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime)


class MessageLog(Base):
    """Human-readable log of every message in and out, for the clinic dashboard."""

    __tablename__ = "message_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), index=True)
    conversation_id: Mapped[int] = mapped_column(ForeignKey("conversations.id"), index=True)
    direction: Mapped[str] = mapped_column(String(10))  # in | out | staff
    sender: Mapped[str] = mapped_column(String(20))  # patient | agent | staff | system
    text: Mapped[str] = mapped_column(Text)
    # Provider message id (e.g. WhatsApp wamid). Unique so webhook retries are processed once.
    external_id: Mapped[str | None] = mapped_column(String(128), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
