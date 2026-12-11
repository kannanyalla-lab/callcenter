"""Appointment booking.

The agent only talks to a BookingProvider. BuiltinBookingProvider uses this platform's own
calendar tables; a clinic with its own HIS / PMS / Practo-style system gets a provider that calls
that system's API instead, without changing the agent.
"""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import Appointment, Doctor, Patient, Tenant
from app.timeutil import to_local, to_utc, utcnow


class BookingError(Exception):
    """A booking request that can't be done; the message is safe to show the model."""


@dataclass(frozen=True)
class Slot:
    doctor_id: int
    start_utc: datetime
    end_utc: datetime


class BookingProvider(Protocol):
    def find_slots(
        self, doctor_id: int, from_date: date, to_date: date, limit: int = 12
    ) -> list[Slot]: ...

    def book(
        self, doctor_id: int, start_utc: datetime, patient: Patient, patient_name: str,
        reason: str, channel: str,
    ) -> Appointment: ...

    def reschedule(self, appointment_id: int, patient: Patient, new_start_utc: datetime) -> Appointment: ...

    def cancel(self, appointment_id: int, patient: Patient) -> Appointment: ...

    def upcoming_for_patient(self, patient: Patient) -> list[Appointment]: ...


# How far ahead patients may book, and the minimum notice for a new slot.
MAX_DAYS_AHEAD = 60
MIN_NOTICE = timedelta(minutes=30)


class BuiltinBookingProvider:
    def __init__(self, db: Session, tenant: Tenant):
        self.db = db
        self.tenant = tenant

    # -- helpers ---------------------------------------------------------------------------

    def _doctor(self, doctor_id: int) -> Doctor:
        doctor = self.db.get(Doctor, doctor_id)
        if doctor is None or doctor.tenant_id != self.tenant.id or not doctor.active:
            raise BookingError(f"No active doctor with id {doctor_id} at this clinic.")
        return doctor

    def _own_appointment(self, appointment_id: int, patient: Patient) -> Appointment:
        appt = self.db.get(Appointment, appointment_id)
        if (
            appt is None
            or appt.tenant_id != self.tenant.id
            or appt.patient_id != patient.id
        ):
            raise BookingError(f"No appointment {appointment_id} for this patient.")
        if appt.status != "booked":
            raise BookingError(f"Appointment {appointment_id} is already {appt.status}.")
        return appt

    def _booked_starts(self, doctor_id: int, start: datetime, end: datetime, exclude_id: int | None = None):
        q = select(Appointment.start_at).where(
            Appointment.doctor_id == doctor_id,
            Appointment.status == "booked",
            Appointment.start_at >= start,
            Appointment.start_at < end,
        )
        if exclude_id is not None:
            q = q.where(Appointment.id != exclude_id)
        return set(self.db.scalars(q))

    def _all_slots(self, doctor: Doctor, from_date: date, to_date: date):
        """Every slot in the doctor's weekly sessions, in UTC, ignoring bookings."""
        tz = self.tenant.timezone
        step = timedelta(minutes=doctor.slot_minutes)
        day = from_date
        while day <= to_date:
            for av in sorted(doctor.availability, key=lambda a: a.start_time):
                if av.weekday != day.weekday():
                    continue
                t = datetime.combine(day, av.start_time)
                end = datetime.combine(day, av.end_time)
                while t + step <= end:
                    yield to_utc(t, tz), to_utc(t + step, tz)
                    t += step
            day += timedelta(days=1)

    def _check_slot(self, doctor: Doctor, start_utc: datetime, exclude_id: int | None = None) -> datetime:
        now = utcnow()
        if start_utc < now + MIN_NOTICE:
            raise BookingError("That time is in the past or too soon. Offer a later slot.")
        if start_utc > now + timedelta(days=MAX_DAYS_AHEAD):
            raise BookingError(f"Bookings open only {MAX_DAYS_AHEAD} days ahead.")
        local_day = to_local(start_utc, self.tenant.timezone).date()
        for s, e in self._all_slots(doctor, local_day, local_day):
            if s == start_utc:
                if s in self._booked_starts(doctor.id, s, e, exclude_id):
                    raise BookingError("That slot was just taken. Offer other free slots.")
                return e
        raise BookingError("That time is not one of the doctor's slots. Use find_slots first.")

    # -- BookingProvider -------------------------------------------------------------------

    def find_slots(self, doctor_id: int, from_date: date, to_date: date, limit: int = 12) -> list[Slot]:
        doctor = self._doctor(doctor_id)
        today = to_local(utcnow(), self.tenant.timezone).date()
        from_date = max(from_date, today)
        to_date = min(to_date, today + timedelta(days=MAX_DAYS_AHEAD), from_date + timedelta(days=14))
        if to_date < from_date:
            return []
        window_start = to_utc(datetime.combine(from_date, datetime.min.time()), self.tenant.timezone)
        window_end = to_utc(datetime.combine(to_date + timedelta(days=1), datetime.min.time()), self.tenant.timezone)
        taken = self._booked_starts(doctor.id, window_start, window_end)
        earliest = utcnow() + MIN_NOTICE
        slots: list[Slot] = []
        for s, e in self._all_slots(doctor, from_date, to_date):
            if s >= earliest and s not in taken:
                slots.append(Slot(doctor.id, s, e))
                if len(slots) >= limit:
                    break
        return slots

    def book(self, doctor_id, start_utc, patient, patient_name, reason, channel) -> Appointment:
        doctor = self._doctor(doctor_id)
        end_utc = self._check_slot(doctor, start_utc)
        appt = Appointment(
            tenant_id=self.tenant.id,
            doctor_id=doctor.id,
            patient_id=patient.id,
            patient_name=patient_name,
            start_at=start_utc,
            end_at=end_utc,
            reason=reason,
            channel=channel,
        )
        if patient_name and not patient.name:
            patient.name = patient_name
        self.db.add(appt)
        self._commit_slot()
        return appt

    def _commit_slot(self) -> None:
        try:
            self.db.commit()
        except IntegrityError:
            self.db.rollback()
            raise BookingError("That slot was just taken. Offer other free slots.") from None

    def reschedule(self, appointment_id, patient, new_start_utc) -> Appointment:
        appt = self._own_appointment(appointment_id, patient)
        end_utc = self._check_slot(appt.doctor, new_start_utc, exclude_id=appt.id)
        appt.start_at, appt.end_at = new_start_utc, end_utc
        self._commit_slot()
        return appt

    def cancel(self, appointment_id, patient) -> Appointment:
        appt = self._own_appointment(appointment_id, patient)
        appt.status = "cancelled"
        self.db.commit()
        return appt

    def upcoming_for_patient(self, patient: Patient) -> list[Appointment]:
        return list(
            self.db.scalars(
                select(Appointment)
                .where(
                    Appointment.tenant_id == self.tenant.id,
                    Appointment.patient_id == patient.id,
                    Appointment.status == "booked",
                    Appointment.start_at >= utcnow(),
                )
                .order_by(Appointment.start_at)
            )
        )


def get_booking_provider(db: Session, tenant: Tenant) -> BookingProvider:
    """Pick the provider for a clinic. Only the built-in calendar exists in milestone 1."""
    return BuiltinBookingProvider(db, tenant)
