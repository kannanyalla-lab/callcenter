import os
from datetime import time, timedelta
from types import SimpleNamespace

import pytest

os.environ.setdefault("ADMIN_API_KEY", "test-admin")
os.environ.setdefault("WHATSAPP_APP_SECRET", "test-secret")
os.environ.setdefault("WHATSAPP_VERIFY_TOKEN", "test-verify")

from app import db as dbmod  # noqa: E402
from app.models import Availability, Doctor, Tenant  # noqa: E402
from app.timeutil import to_local, utcnow  # noqa: E402


# Set TEST_DATABASE_URL (e.g. postgresql+psycopg://...) to run the suite against Postgres.
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "sqlite://")


@pytest.fixture(autouse=True)
def database():
    dbmod.init_engine(TEST_DATABASE_URL)
    dbmod.Base.metadata.drop_all(dbmod.get_engine())
    dbmod.create_all()
    yield
    dbmod.get_engine().dispose()


@pytest.fixture
def db(database):
    s = dbmod.new_session()
    yield s
    s.close()


@pytest.fixture
def tenant(db):
    t = Tenant(
        name="Sunrise Clinic", slug="sunrise", languages=["ml", "en"],
        knowledge="OP timings 9 AM to 1 PM every day. Address: MG Road, Thiruvananthapuram.",
        staff_whatsapp="919000000001", whatsapp_phone_number_id="PNID1", whatsapp_access_token="tok",
    )
    db.add(t)
    db.commit()
    return t


@pytest.fixture
def doctor(db, tenant):
    d = Doctor(tenant_id=tenant.id, name="Dr Meera Nair", department="Cardiology",
               consultation_fee=500, slot_minutes=30, languages=["ml", "en"])
    d.availability = [Availability(weekday=w, start_time=time(9), end_time=time(13)) for w in range(7)]
    db.add(d)
    db.commit()
    return d


@pytest.fixture
def tomorrow(tenant):
    """Tomorrow's date in the clinic's time zone."""
    return (to_local(utcnow(), tenant.timezone) + timedelta(days=1)).date()


class CaptureOutbox:
    def __init__(self):
        self.sent: list[tuple[str, str]] = []

    def send_text(self, to, text):
        self.sent.append((to, text))


@pytest.fixture
def outbox():
    return CaptureOutbox()


def text_block(text):
    return {"type": "text", "text": text}


def tool_block(id_, name, inp):
    return {"type": "tool_use", "id": id_, "name": name, "input": inp}


class FakeClaude:
    """Plays back scripted responses and records every request."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests: list[dict] = []

    def create(self, **kwargs):
        import copy

        self.requests.append(copy.deepcopy(kwargs))
        if not self.responses:
            raise AssertionError("FakeClaude ran out of scripted responses")
        content, stop = self.responses.pop(0)
        return SimpleNamespace(content=content, stop_reason=stop)
