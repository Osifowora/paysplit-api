"""Adapter tests against simulated HTTP responses, plus the provider-agnostic architecture rule."""
import ast
import json
from pathlib import Path

import httpx
import pytest

from app.providers.base import BankRecipient, ProviderError
from app.providers.dojah import DojahClient, DojahVerificationProvider
from app.providers.hepaid import HePaidClient, HePaidPaymentProvider, sign_webhook
from app.providers.prembly import PremblyVerificationProvider

APP = Path(__file__).resolve().parents[1] / "app"


# ---------------------------------------------------------------- architecture


@pytest.mark.parametrize("module", ["services/engine.py", "services/split_engine.py", "services/ledger.py"])
def test_core_never_imports_a_vendor_adapter(module):
    tree = ast.parse((APP / module).read_text(encoding="utf-8"))
    imported = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    imported |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    vendor = {m for m in imported if m.startswith("app.providers") and m != "app.providers.base"}
    assert not vendor, f"{module} imports {vendor}; use the ports in app.providers.base"


# ---------------------------------------------------------------- Prembly


def prembly(routes: dict) -> PremblyVerificationProvider:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["X-API-Key"] == "test_sk_x"
        status, body = routes[request.url.path]
        return httpx.Response(status, json=body)
    return PremblyVerificationProvider("https://api.prembly.com", "test_sk_x", transport=httpx.MockTransport(handler))


LIVE = "/api/v1/verification/api/liveliness_check/"
FACE = "/api/v1/verification/api/bvn_w_face/"


def test_prembly_lookup_maps_names():
    p = prembly({"/api/v1/verification/api/bvn_basic/": (200, {
        "status": True, "response_code": "00", "data": {"firstName": "Ada", "lastName": "Obi"}})})
    rec = p.lookup_identity("bvn", "22222222222")
    assert (rec.first_name, rec.last_name) == ("Ada", "Obi")


def test_prembly_not_found_comes_back_as_http_200():
    p = prembly({"/api/v1/verification/api/nin_basic/": (200, {
        "status": False, "response_code": "01", "message": "Record not found"})})
    with pytest.raises(ProviderError) as e:
        p.lookup_identity("nin", "70123456789")
    assert e.value.code == "not_found"


@pytest.mark.parametrize("pct,face_msg,expected", [
    (99.9, "Face Match", "approved"), (90.0, "Face Match", "approved"),
    (75.0, "Face Match", "rejected"), (99.0, "No Match", "rejected"),
])
def test_prembly_liveness_needs_live_face_and_match(pct, face_msg, expected):
    p = prembly({
        LIVE: (200, {"response_code": "00", "data": {"confidence": pct / 100, "confidence_in_percentage": pct}}),
        FACE: (200, {"response_code": "00", "data": {"face_data": {"status": face_msg == "Face Match",
                                                                   "message": face_msg, "confidence": 90}}}),
    })
    assert p.check_liveness("bvn", "1" * 11, "abc").status == expected


def test_prembly_no_face_is_a_provider_error():
    p = prembly({LIVE: (422, {"detail": "No face detected"})})
    with pytest.raises(ProviderError) as e:
        p.check_liveness("bvn", "1" * 11, "abc")
    assert e.value.status == 422 and not e.value.retryable


# ---------------------------------------------------------------- Dojah


def dojah(routes: dict) -> DojahVerificationProvider:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["AppId"] == "app" and request.headers["Authorization"] == "test_sk"
        status, body = routes[request.url.path]
        return httpx.Response(status, json=body)
    return DojahVerificationProvider(DojahClient("https://sandbox.dojah.io", "app", "test_sk",
                                                 transport=httpx.MockTransport(handler)))


def test_dojah_lookup_and_liveness():
    d = dojah({
        "/api/v1/kyc/bvn/full": (200, {"entity": {"first_name": "John", "middle_name": "Doe", "last_name": "Adamu"}}),
        "/api/v1/ml/liveness": (200, {"entity": {"liveness": {"liveness_check": True, "liveness_probability": 98}}}),
        "/api/v1/kyc/bvn/verify": (200, {"entity": {"selfie_verification": {"match": False, "confidence_value": 12}}}),
    })
    assert d.lookup_identity("bvn", "22222222222").last_name == "Adamu"
    result = d.check_liveness("bvn", "22222222222", "abc")
    assert result.status == "rejected" and result.face_match_confidence == 12  # live, but not the same face


def test_dojah_unknown_id_is_not_found():
    d = dojah({"/api/v1/kyc/nin": (404, {"error": "NIN not found"})})
    with pytest.raises(ProviderError) as e:
        d.lookup_identity("nin", "70123456789")
    assert e.value.code == "not_found"


# ---------------------------------------------------------------- HePaid


def hepaid(handler) -> HePaidPaymentProvider:
    return HePaidPaymentProvider(HePaidClient("https://hp.test/v1", "hp_test_sk", transport=httpx.MockTransport(handler)))


def ok(data):
    return httpx.Response(200, json={"success": True, "data": data})


def test_hepaid_statuses_are_normalised():
    states = iter(["Processing", "Succeeded", "Failed", "Reversed"])
    p = hepaid(lambda r: ok({"reference": "ps.1", "status": next(states), "fee": 1075}))
    assert [p.get_transfer("ps.1").status for _ in range(4)] == ["pending", "success", "failed", "reversed"]


def test_hepaid_duplicate_transfer_reads_existing_state():
    def handler(r):
        if r.method == "POST":
            return httpx.Response(409, json={"success": False, "error": {"code": "duplicate_reference"}})
        return ok({"reference": "ps.1", "status": "Succeeded", "id": "t1"})
    res = hepaid(handler).transfer("ps.1", 5000, "x", BankRecipient("058", "0123456789", "A B"), "col.1")
    assert res.status == "success" and res.provider_id == "t1"


def test_hepaid_outage_is_retryable():
    p = hepaid(lambda r: httpx.Response(503, json={"success": False, "error": {"code": "gateway_unavailable"}}))
    with pytest.raises(ProviderError) as e:
        p.get_transfer("ps.1")
    assert e.value.retryable


def test_hepaid_income_excludes_own_movements():
    items = [{"type": "TopUp", "amount": 100, "reference": "a"}, {"type": "Credit", "amount": 50, "reference": "b"},
             {"type": "Credit", "amount": 50, "reference": "ps.own"}, {"type": "Withdrawal", "amount": -9, "reference": "c"}]
    credits = hepaid(lambda r: ok({"items": items})).list_incoming_credits("col.1")
    assert [c.reference for c in credits] == ["a", "b"]


def test_hepaid_webhook_is_normalised(monkeypatch):
    p = hepaid(lambda r: ok({}))
    body = json.dumps({"id": "evt1", "type": "wallet.credited", "data": {
        "wallet": {"reference": "col.1"}, "transaction": {"reference": "tx1", "amount": 600, "status": "Succeeded",
                                                          "sender": {"accountName": "ACME"}}}}).encode()
    assert p.verify_webhook(body, {"HePaid-Signature": sign_webhook(body, "whsec_test")})
    assert not p.verify_webhook(body, {"HePaid-Signature": "t=1,v1=bad"})
    ev = p.parse_webhook(body)
    assert ev.kind == "credit" and ev.account_reference == "col.1" and ev.credit.amount_kobo == 600


# ---------------------------------------------------------------- region router


def test_region_router_picks_nigeria_and_refuses_other_countries(monkeypatch):
    from app.providers import registry
    from app.providers.base import UnsupportedRegion
    monkeypatch.setattr(registry, "_verification_override", None)
    monkeypatch.setattr(registry, "_verification", {})
    assert registry.verification_provider("ng").country == "NG"
    with pytest.raises(UnsupportedRegion):
        registry.verification_provider("GH")
