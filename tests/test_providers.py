import json

import httpx
import pytest

from app.services.kyc import KycError
from app.services.prembly import PremblyClient


def client(routes: dict) -> PremblyClient:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["X-API-Key"] == "test_sk_x"
        status, body = routes[request.url.path]
        return httpx.Response(status, json=body)
    return PremblyClient("https://api.prembly.com", "test_sk_x", transport=httpx.MockTransport(handler))


def test_bvn_lookup_maps_names():
    c = client({"/api/v1/verification/api/bvn_basic/": (200, {
        "status": True, "response_code": "00", "data": {"firstName": "Ada", "lastName": "Obi"}})})
    assert c.lookup_bvn("22222222222") == {"first_name": "Ada", "last_name": "Obi"}


def test_not_found_comes_back_as_http_200_and_is_an_error():
    c = client({"/api/v1/verification/api/nin_basic/": (200, {
        "status": False, "response_code": "01", "message": "Record not found"})})
    with pytest.raises(KycError) as e:
        c.lookup_nin("70123456789")
    assert e.value.status == 404


def test_face_match_and_mismatch():
    match = {"/api/v1/verification/api/bvn_w_face/": (200, {"status": True, "response_code": "00", "data": {
        "face_data": {"status": True, "message": "Face Match", "confidence": 97.2}}})}
    assert client(match).verify_selfie("bvn", "1" * 11, "abc", 80)["selfie_verification"]["match"] is True
    no = {"/api/v1/verification/api/nin_w_face/": (200, {"status": True, "response_code": "00", "data": {
        "face_data": {"status": False, "message": "No Match", "confidence": 12.0}}})}
    assert client(no).verify_selfie("nin", "1" * 11, "abc", 80)["selfie_verification"]["match"] is False


@pytest.mark.parametrize("pct,expected", [(99.9, True), (90.0, True), (75.0, False)])
def test_liveness_threshold(pct, expected):
    c = client({"/api/v1/verification/api/liveliness_check/": (200, {
        "status": True, "response_code": "00", "data": {"confidence": pct / 100, "confidence_in_percentage": pct}})})
    assert c.liveness("abc")["liveness"]["liveness_check"] is expected


def test_no_face_is_a_provider_error():
    c = client({"/api/v1/verification/api/liveliness_check/": (422, {"detail": "No face detected"})})
    with pytest.raises(KycError) as e:
        c.liveness("abc")
    assert e.value.status == 422
