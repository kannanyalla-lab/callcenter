from datetime import datetime, time, timedelta

import pytest

from app.booking import BookingError, BuiltinBookingProvider
from app.models import Patient
from app.timeutil import to_local, to_utc


def _patient(db, tenant, phone="919111111111"):
    p = Patient(tenant_id=tenant.id, phone=phone)
    db.add(p)
    db.commit()
    return p


def test_slots_follow_sessions_and_skip_bookings(db, tenant, doctor, tomorrow):
    bp = BuiltinBookingProvider(db, tenant)
    slots = bp.find_slots(doctor.id, tomorrow, tomorrow, limit=50)
    starts = [to_local(s.start_utc, tenant.timezone).time() for s in slots]
    assert starts == [time(9), time(9, 30), time(10), time(10, 30), time(11), time(11, 30), time(12), time(12, 30)]

    p = _patient(db, tenant)
    bp.book(doctor.id, slots[0].start_utc, p, "Anil", "chest checkup", "dev")
    again = bp.find_slots(doctor.id, tomorrow, tomorrow, limit=50)
    assert slots[0].start_utc not in {s.start_utc for s in again}
    assert len(again) == 7


def test_double_booking_rejected(db, tenant, doctor, tomorrow):
    bp = BuiltinBookingProvider(db, tenant)
    start = to_utc(datetime.combine(tomorrow, time(10)), tenant.timezone)
    bp.book(doctor.id, start, _patient(db, tenant, "911"), "A", "", "dev")
    with pytest.raises(BookingError, match="taken"):
        bp.book(doctor.id, start, _patient(db, tenant, "912"), "B", "", "dev")


def test_rejects_off_grid_and_past_times(db, tenant, doctor, tomorrow):
    bp = BuiltinBookingProvider(db, tenant)
    p = _patient(db, tenant)
    with pytest.raises(BookingError, match="not one of"):
        bp.book(doctor.id, to_utc(datetime.combine(tomorrow, time(10, 10)), tenant.timezone), p, "A", "", "dev")
    with pytest.raises(BookingError, match="not one of"):
        bp.book(doctor.id, to_utc(datetime.combine(tomorrow, time(15)), tenant.timezone), p, "A", "", "dev")
    yesterday = tomorrow - timedelta(days=2)
    with pytest.raises(BookingError, match="past"):
        bp.book(doctor.id, to_utc(datetime.combine(yesterday, time(10)), tenant.timezone), p, "A", "", "dev")


def test_reschedule_and_cancel_only_own(db, tenant, doctor, tomorrow):
    bp = BuiltinBookingProvider(db, tenant)
    owner, other = _patient(db, tenant, "911"), _patient(db, tenant, "912")
    appt = bp.book(doctor.id, to_utc(datetime.combine(tomorrow, time(9)), tenant.timezone), owner, "A", "", "dev")

    with pytest.raises(BookingError):
        bp.cancel(appt.id, other)

    new_start = to_utc(datetime.combine(tomorrow, time(11)), tenant.timezone)
    bp.reschedule(appt.id, owner, new_start)
    assert appt.start_at == new_start
    assert [a.id for a in bp.upcoming_for_patient(owner)] == [appt.id]

    bp.cancel(appt.id, owner)
    assert appt.status == "cancelled"
    assert bp.upcoming_for_patient(owner) == []
    # the freed slot can be booked again
    bp.book(doctor.id, new_start, other, "B", "", "dev")
