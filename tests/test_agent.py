import json

from sqlalchemy import select

from app.conversations import handle_patient_message, handle_staff_message
from app.models import Appointment, Conversation, MessageLog
from tests.conftest import FakeClaude, text_block, tool_block

PATIENT = "919111111111"
STAFF = "919000000001"


def _tool_results(request):
    last = request["messages"][-1]
    assert last["role"] == "user"
    return [json.loads(b["content"]) if not b.get("is_error") else b["content"] for b in last["content"]]


def test_books_appointment_end_to_end(db, tenant, doctor, tomorrow, outbox):
    day = tomorrow.isoformat()
    fake = FakeClaude([
        ([tool_block("t1", "find_slots", {"doctor_id": doctor.id, "from_date": day, "to_date": day})], "tool_use"),
        ([text_block("Dr Meera has 9:00, 9:30 and 10:00 tomorrow. Which suits you?")], "end_turn"),
        ([tool_block("t2", "book_appointment", {
            "doctor_id": doctor.id, "start_time": f"{day}T09:30", "patient_name": "Anil Kumar", "reason": "checkup"})],
         "tool_use"),
        ([text_block("Booked: Dr Meera Nair, tomorrow 9:30 AM, for Anil Kumar.")], "end_turn"),
    ])

    r1 = handle_patient_message(db, tenant, "whatsapp", PATIENT, "ente achanu cardiology appointment venam", outbox, client=fake)
    assert r1.replies == ["Dr Meera has 9:00, 9:30 and 10:00 tomorrow. Which suits you?"]
    slots = _tool_results(fake.requests[1])[0]["free_slots"]
    assert slots[0].startswith(f"{day}T09:00")

    r2 = handle_patient_message(db, tenant, "whatsapp", PATIENT, "9:30, Anil Kumar", outbox, client=fake)
    assert "Booked" in r2.replies[0]
    appt = db.scalar(select(Appointment))
    assert appt.patient_name == "Anil Kumar" and appt.channel == "whatsapp"

    # Replies went to the patient; no staff alerts.
    assert [to for to, _ in outbox.sent] == [PATIENT, PATIENT]

    # History is append-only: turn 2 starts with turn 1's exact messages.
    first_turn_final = fake.requests[1]["messages"]
    assert fake.requests[2]["messages"][: len(first_turn_final)] == first_turn_final
    # First turn carries the patient context; later turns don't repeat it.
    assert fake.requests[0]["messages"][0]["content"][0]["text"].startswith("[Patient context]")
    assert "[Patient context]" not in json.dumps(fake.requests[2]["messages"][-1])

    req = fake.requests[0]
    assert req["model"] == "claude-opus-5-5"
    assert req["fallbacks"] == "default"
    assert req["output_config"] == {"effort": "medium"}
    assert "Sunrise Clinic" in req["system"] and "Malayalam" in req["system"]
    # The system prompt is identical across turns (so it caches).
    assert all(r["system"] == req["system"] for r in fake.requests)


def test_tool_errors_go_back_to_model(db, tenant, doctor, tomorrow, outbox):
    fake = FakeClaude([
        ([tool_block("t1", "book_appointment", {
            "doctor_id": doctor.id, "start_time": f"{tomorrow}T09:10", "patient_name": "A", "reason": ""})], "tool_use"),
        ([text_block("That time isn't available. Shall I check free slots?")], "end_turn"),
    ])
    handle_patient_message(db, tenant, "whatsapp", PATIENT, "book 9:10", outbox, client=fake)
    result = fake.requests[1]["messages"][-1]["content"][0]
    assert result["is_error"] is True and "not one of" in result["content"]
    assert db.scalar(select(Appointment)) is None


def test_handoff_staff_relay_and_resume(db, tenant, doctor, outbox):
    fake = FakeClaude([
        ([tool_block("t1", "handoff_to_staff", {"reason": "Billing question", "summary": "Wants refund", "urgent": False})], "tool_use"),
        ([text_block("I've asked our staff to help with the refund. They'll reply here.")], "end_turn"),
    ])
    r = handle_patient_message(db, tenant, "whatsapp", PATIENT, "I want a refund", outbox, client=fake)
    assert r.handed_off
    conv = db.get(Conversation, r.conversation_id)
    assert conv.status == "handoff"
    alert = [t for to, t in outbox.sent if to == STAFF][0]
    assert f"Chat #{conv.id}" in alert and "Billing question" in alert

    # While staff own the chat, patient messages go to staff and the AI stays quiet.
    outbox.sent.clear()
    r2 = handle_patient_message(db, tenant, "whatsapp", PATIENT, "hello?", outbox, client=FakeClaude([]))
    assert r2.replies == [] and outbox.sent == [(STAFF, f"Chat #{conv.id} (+{PATIENT}): hello?")]

    # Staff answer from their WhatsApp, then hand back.
    outbox.sent.clear()
    assert handle_staff_message(db, tenant, f"#{conv.id} Refund processed, 3-5 days.", outbox) == "sent"
    assert outbox.sent == [(PATIENT, "Refund processed, 3-5 days.")]
    handle_staff_message(db, tenant, f"#{conv.id} done", outbox)
    assert db.get(Conversation, conv.id).status == "active"

    # The assistant sees what staff said when it picks up again.
    fake2 = FakeClaude([([text_block("Glad that's sorted!")], "end_turn")])
    handle_patient_message(db, tenant, "whatsapp", PATIENT, "thanks", outbox, client=fake2)
    last_user = fake2.requests[0]["messages"][-1]["content"]
    assert any("Refund processed" in b["text"] for b in last_user)


def test_staff_cannot_touch_other_clinics_chats(db, tenant, outbox):
    from app.models import Tenant

    other = Tenant(name="Other", slug="other", staff_whatsapp="919000000009")
    db.add(other)
    db.commit()
    fake = FakeClaude([([text_block("Hi!")], "end_turn")])
    r = handle_patient_message(db, tenant, "whatsapp", PATIENT, "hi", outbox, client=fake)
    assert handle_staff_message(db, other, f"#{r.conversation_id} hello", outbox) == f"No chat #{r.conversation_id} found."


def test_emergency_gets_safety_line_and_staff_alert(db, tenant, outbox):
    fake = FakeClaude([
        ([tool_block("t1", "handoff_to_staff", {"reason": "Emergency", "summary": "chest pain", "urgent": True})], "tool_use"),
        ([text_block("Please call 108 now. Our staff have been alerted.")], "end_turn"),
    ])
    r = handle_patient_message(db, tenant, "whatsapp", PATIENT, "my father has severe chest pain", outbox, client=fake)
    assert r.replies[0].startswith("If this is an emergency, please call 108")
    staff_msgs = [t for to, t in outbox.sent if to == STAFF]
    assert staff_msgs[0].startswith("URGENT: possible emergency")
    assert any(m.startswith("URGENT: Chat #") for m in staff_msgs)


def test_duplicate_webhook_delivery_processed_once(db, tenant, outbox):
    fake = FakeClaude([([text_block("Hello! How can I help?")], "end_turn")])
    handle_patient_message(db, tenant, "whatsapp", PATIENT, "hi", outbox, external_id="wamid.1", client=fake)
    r = handle_patient_message(db, tenant, "whatsapp", PATIENT, "hi", outbox, external_id="wamid.1", client=fake)
    assert r.duplicate and len(fake.requests) == 1
    assert db.scalar(select(MessageLog).where(MessageLog.external_id == "wamid.1")) is not None


def test_refusal_hands_off(db, tenant, outbox):
    fake = FakeClaude([([], "refusal")])
    r = handle_patient_message(db, tenant, "whatsapp", PATIENT, "something", outbox, client=fake)
    assert r.handed_off and "front-desk" in r.replies[0]
