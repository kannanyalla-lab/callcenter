import asyncio
import copy
from types import SimpleNamespace

from sqlalchemy import select

from app.models import Appointment, Call, MessageLog
from app.voice.calls import digits, find_tenant_by_number, finish_call, start_call
from app.voice.engine import VoiceEngine
from tests.conftest import text_block, tool_block


class FakeStream:
    def __init__(self, content, stop):
        self.content, self.stop = content, stop

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    @property
    def text_stream(self):
        async def gen():
            for b in self.content:
                if b["type"] == "text":
                    for word in b["text"].split(" "):
                        yield word + " "

        return gen()

    async def get_final_message(self):
        return SimpleNamespace(content=self.content, stop_reason=self.stop)


class FakeAsyncClaude:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def stream(self, **kwargs):
        self.requests.append(copy.deepcopy(kwargs))
        content, stop = self.responses.pop(0)
        return FakeStream(content, stop)


class Outbox:
    def __init__(self):
        self.texts, self.templates = [], []

    def send_text(self, to, text):
        self.texts.append((to, text))

    def send_template(self, to, template, language, params):
        self.templates.append((to, template, language, params))


async def _collect(agen):
    return "".join([c async for c in agen])


def test_number_routing(db, tenant):
    tenant.voice_numbers = ["914712345678"]
    db.commit()
    assert digits("sip:+91 471-234-5678@pbx") == "914712345678"
    assert find_tenant_by_number(db, "+914712345678").id == tenant.id
    assert find_tenant_by_number(db, "04712345678").id == tenant.id  # local format
    assert find_tenant_by_number(db, "+919999999999") is None
    assert find_tenant_by_number(db, "5678") is None  # too short to match on a suffix


def test_withheld_numbers_get_separate_patients(db, tenant):
    _, c1 = start_call(db, tenant, "", "914712345678", "room-1")
    _, c2 = start_call(db, tenant, "", "914712345678", "room-2")
    assert c1.patient_id != c2.patient_id


def test_voice_booking_streams_and_confirms_on_whatsapp(db, tenant, doctor, tomorrow):
    tenant.whatsapp_confirmation_template = "appointment_update"
    db.commit()
    call, conv = start_call(db, tenant, "+919111111111", "+914712345678", "room-1")
    day = tomorrow.isoformat()
    fake = FakeAsyncClaude([
        ([text_block("Let me check."), tool_block("t1", "find_slots", {"doctor_id": doctor.id, "from_date": day, "to_date": day})], "tool_use"),
        ([tool_block("t2", "book_appointment", {"doctor_id": doctor.id, "start_time": f"{day}T10:00", "patient_name": "Anil", "reason": "review"})], "tool_use"),
        ([text_block("Done, tomorrow at ten with Dr Meera.")], "end_turn"),
    ])
    engine = VoiceEngine(db, tenant, conv, transfer_available=False, client=fake)
    spoken = asyncio.run(_collect(engine.respond("naale Dr Meera-ne kaananam, Anil, pathu manikku")))
    assert "Let me check." in spoken and "tomorrow at ten" in spoken

    req = fake.requests[0]
    assert req["model"] == "claude-opus-5-5" and req["output_config"] == {"effort": "low"}
    assert "phone call" in req["system"]
    assert "end_call" in [t["name"] for t in req["tools"]]
    assert db.scalar(select(Appointment)).patient_name == "Anil"

    out = Outbox()
    finish_call(db, call, events=engine.events, handoff=None, transferred=False, language="ml-IN", outbox=out)
    assert call.outcome == "answered" and call.actions == ["booked appointment 1"] and call.language == "ml-IN"
    (to, template, lang, params), = out.templates
    assert to == "919111111111" and template == "appointment_update" and "Anil with Dr Meera Nair" in params[0]
    assert out.texts == []
    # finishing twice does nothing
    finish_call(db, call, events=engine.events, handoff=None, transferred=False, language=None, outbox=out)
    assert len(out.templates) == 1


def test_handoff_without_transfer_alerts_staff(db, tenant):
    call, conv = start_call(db, tenant, "+919111111111", "+914712345678", "room-1")
    fake = FakeAsyncClaude([
        ([tool_block("t1", "handoff_to_staff", {"reason": "Wants the doctor", "summary": "Asking about report", "urgent": False})], "tool_use"),
        ([text_block("I've passed your message on; our staff will call you back.")], "end_turn"),
    ])
    engine = VoiceEngine(db, tenant, conv, transfer_available=False, client=fake)
    asyncio.run(_collect(engine.respond("I want to talk to the doctor")))
    result = fake.requests[1]["messages"][-1]["content"][0]["content"]
    assert "call them back" in result  # no transfer possible, so the model is told to take a message

    out = Outbox()
    finish_call(db, call, events=engine.events, handoff=engine.handoff, transferred=False, language=None, outbox=out)
    assert call.outcome == "message_taken"
    assert out.texts[0][0] == tenant.staff_whatsapp and "Please call back" in out.texts[0][1]


def test_transfer_instruction_when_available(db, tenant):
    _, conv = start_call(db, tenant, "+919111111111", "+914712345678", "room-1")
    fake = FakeAsyncClaude([
        ([tool_block("t1", "handoff_to_staff", {"reason": "Human please", "summary": "", "urgent": False})], "tool_use"),
        ([text_block("Connecting you to the front desk now.")], "end_turn"),
    ])
    engine = VoiceEngine(db, tenant, conv, transfer_available=True, client=fake)
    asyncio.run(_collect(engine.respond("human please")))
    assert "connecting them to the front desk" in fake.requests[1]["messages"][-1]["content"][0]["content"]
    assert engine.handoff is not None


def test_interrupted_turn_keeps_history_valid(db, tenant):
    _, conv = start_call(db, tenant, "+919111111111", "+914712345678", "room-1")
    fake = FakeAsyncClaude([([text_block("Our OP timings are nine to one every day of the week")], "end_turn")])
    engine = VoiceEngine(db, tenant, conv, transfer_available=False, client=fake)

    async def interrupt():
        gen = engine.respond("timings?")
        await gen.__anext__()  # caller hears the first word, then talks over it
        await gen.aclose()

    asyncio.run(interrupt())
    msgs = conv.model_messages
    assert [m["role"] for m in msgs] == ["user", "assistant"]
    assert msgs[1]["content"][0]["text"] == "Our"

    # Next turn appends cleanly.
    fake.responses.append(([text_block("Sure.")], "end_turn"))
    asyncio.run(_collect(engine.respond("sorry, go on")))
    assert [m["role"] for m in conv.model_messages] == ["user", "assistant", "user", "assistant"]
    logged = [m.sender for m in db.scalars(select(MessageLog).where(MessageLog.conversation_id == conv.id))]
    assert logged == ["patient", "agent", "patient", "agent"]


def test_end_call_flag(db, tenant):
    _, conv = start_call(db, tenant, "+919111111111", "+914712345678", "room-1")
    fake = FakeAsyncClaude([
        ([tool_block("t1", "end_call", {})], "tool_use"),
        ([text_block("Thank you for calling. Goodbye!")], "end_turn"),
    ])
    engine = VoiceEngine(db, tenant, conv, transfer_available=False, client=fake)
    asyncio.run(_collect(engine.respond("that's all, thanks")))
    assert engine.end_call_requested
    assert db.scalar(select(Call)).outcome == "answered"
