import json
import os
import tempfile
import uuid

# Configure before the app is imported.
_DB = os.path.join(tempfile.mkdtemp(), "test.db")
os.environ.update(
    # Set TEST_DATABASE_URL to run the suite against Postgres (use a throwaway database: tables are dropped).
    DATABASE_URL=os.environ.get("TEST_DATABASE_URL") or f"sqlite:///{_DB}",
    APP_ENV="test",
    JWT_SECRET="test-secret-test-secret-test-secret-123",
    FIELD_ENCRYPTION_KEY="kQ5o0XvNnB7y1r1d7Q4o5dJzH2y8qk0m9pLwR3sT6uE=",
    HEPAID_WEBHOOK_SECRET="whsec_test",
    CRON_SECRET="cron-test",
    SMTP_HOST="",
    SENTRY_DSN="",  # never report test runs
)

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.db import Base, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.security import rate_limiter  # noqa: E402
from app.providers import hepaid as hepaid_mod  # noqa: E402
from app.providers import registry  # noqa: E402
from app.providers.base import IdentityRecord, LivenessResult  # noqa: E402
from app.services import notify as notify_mod  # noqa: E402
from app.providers.hepaid import HePaidError, sign_webhook  # noqa: E402


class FakeHePaid:
    """In-memory stand-in for HePaid that honours references like the real API."""

    def __init__(self):
        self.wallets, self.transfers, self.credits = {}, {}, {}
        self.transfer_calls = 0
        self.next_transfer_error: HePaidError | None = None
        self.fee = 1075

    def create_wallet(self, *, reference, email, external_id, name, identity_type, identity_number,
                      account_name=None, phone=None):
        self.wallets.setdefault(reference, {
            "id": str(uuid.uuid4()), "reference": reference, "status": "Active",
            "fundingAccount": {"accountName": account_name, "accounts": [{
                "bankCode": "035", "bankName": "Wema Bank", "accountNumber": f"{len(self.wallets) + 7000000000}",
                "accountName": account_name}]},
            "balance": {"available": 0, "inTransit": 0},
        })
        return self.wallets[reference]

    def get_wallet(self, reference):
        return self.wallets[reference]

    def list_wallet_transactions(self, reference, page=1, page_size=50):
        return {"items": self.wallets[reference].get("entries", []), "page": 1, "pageSize": 50}

    def credit_wallet(self, *, wallet_reference, reference, amount, narration, source_wallet_reference=None):
        if source_wallet_reference is None and reference not in self.credits:  # a pay-in from the merchant balance
            self.wallets.setdefault(wallet_reference, {}).setdefault("entries", []).append(
                {"type": "Credit", "reference": reference, "amount": amount, "status": "Succeeded",
                 "sender": {"accountName": "PaySplit test payroll"}})
        self.credits.setdefault(reference, {"id": str(uuid.uuid4()), "reference": reference, "amount": amount})
        return self.credits[reference]

    def create_transfer(self, *, reference, amount, narration, bank_code, account_number, account_name,
                        bank_name=None, source_wallet=None):
        self.transfer_calls += 1
        if self.next_transfer_error:
            err, self.next_transfer_error = self.next_transfer_error, None
            raise err
        self.transfers.setdefault(reference, {
            "id": str(uuid.uuid4()), "reference": reference, "status": "Processing", "amount": amount,
            "fee": self.fee, "failureReason": None})
        return self.transfers[reference]

    def get_transfer(self, reference):
        return self.transfers[reference]

    def list_banks(self):
        return [{"code": "058", "name": "GTBank"}, {"code": "044", "name": "Access Bank"}]

    def resolve_account(self, bank_code, account_number):
        return {"bankCode": bank_code, "accountNumber": account_number, "accountName": f"HOLDER {account_number[-4:]}",
                "bankName": "GTBank"}


class FakeVerification:
    """Stands in at the VerificationProvider port (adapters have their own tests)."""
    name, country = "fake", "NG"

    def lookup_identity(self, id_type, id_number):
        return IdentityRecord("Ada", "Obi")

    def check_liveness(self, id_type, id_number, selfie_b64):
        return LivenessResult("approved", 97, 95)


@pytest.fixture(scope="session")
def _schema():
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)


@pytest.fixture(autouse=True)
def fresh_db(_schema):
    if engine.dialect.name == "postgresql":
        # One round trip instead of dropping and recreating every table.
        tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
        with engine.begin() as conn:
            conn.exec_driver_sql(f"TRUNCATE {tables} CASCADE")
    else:
        Base.metadata.drop_all(engine)
        Base.metadata.create_all(engine)
    rate_limiter.reset()
    yield


@pytest.fixture
def hepaid():
    fake = FakeHePaid()
    hepaid_mod.set_hepaid(fake)
    return fake


@pytest.fixture
def emails():
    notify_mod.sent_emails = []
    yield notify_mod.sent_emails
    notify_mod.sent_emails = None


@pytest.fixture
def client(hepaid, emails):
    registry.set_verification_provider(FakeVerification())
    with TestClient(app) as c:
        yield c


def email_code(email):
    """The latest verification code emailed to this address (tests capture emails)."""
    import re
    mail = [m for m in notify_mod.sent_emails if m["to"] == email and "Verify" in m["subject"]][-1]
    return re.search(r"\b(\d{6})\b", mail["text"]).group(1)


def signup(client, email="ada@example.com", name="Ada Obi", verify=True, profile=True):
    first, last = name.split(" ", 1)
    r = client.post("/v1/auth/signup", json={"email": email, "password": "Passw0rd!", "confirm_password": "Passw0rd!",
                                             "first_name": first, "last_name": last})
    assert r.status_code == 201, r.text
    h = {"Authorization": f"Bearer {r.json()['access_token']}"}
    if verify:
        r = client.post("/v1/auth/email/verify", json={"code": email_code(email)}, headers=h)
        assert r.status_code == 200 and r.json()["email_verified"], r.text
    if verify and profile:
        r = client.patch("/v1/me", json={"country": "NG", "phone": "08031234567"}, headers=h)
        assert r.status_code == 200, r.text
    return h


def send_webhook(client, event_type, data, event_id=None):
    body = json.dumps({"id": event_id or str(uuid.uuid4()), "type": event_type, "createdAt": "2026-12-11T10:00:00Z",
                       "mode": "Test", "data": data}).encode()
    return client.post("/v1/webhooks/hepaid", content=body,
                       headers={"HePaid-Signature": sign_webhook(body, "whsec_test"),
                                "Content-Type": "application/json"})
