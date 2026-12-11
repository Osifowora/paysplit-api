"""Prembly (formerly IdentityPass): an alternative Nigerian adapter for the VerificationProvider port.

Sandbox and live share one base URL; the key (test_sk_ / live_sk_) decides. Prembly answers HTTP 200
even when a record isn't found, so success is response_code "00", not the HTTP status.
"""
import httpx

from app.providers.base import IdentityRecord, LivenessResult, ProviderError


class PremblyVerificationProvider:
    name = "prembly"
    country = "NG"

    def __init__(self, base_url: str, api_key: str, liveness_threshold: float = 90.0, timeout: float = 30.0,
                 transport=None):
        self._threshold = liveness_threshold
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"),
            timeout=timeout,
            transport=transport,
            headers={"X-API-Key": api_key, "Accept": "application/json"},
        )

    def _post(self, path: str, body: dict) -> dict:
        try:
            resp = self._http.post(path, json=body)
        except httpx.HTTPError as exc:
            raise ProviderError(0, "network_error", str(exc), retryable=True) from exc
        try:
            payload = resp.json()
        except ValueError:
            payload = {}
        if not resp.is_success:
            msg = str(payload.get("detail") or payload.get("message") or resp.text[:200])
            raise ProviderError(resp.status_code, "provider_error", msg, retryable=resp.status_code >= 500)
        return payload

    def lookup_identity(self, id_type: str, id_number: str) -> IdentityRecord:
        path = "/api/v1/verification/api/bvn_basic/" if id_type == "bvn" else "/api/v1/verification/api/nin_basic/"
        payload = self._post(path, {"number": id_number})
        if payload.get("response_code") != "00" or not payload.get("status"):
            raise ProviderError(404, "not_found", str(payload.get("message") or "record not found"))
        data = payload.get("data") or {}
        return IdentityRecord(
            first_name=(data.get("firstName") or data.get("firstname") or "").strip(),
            last_name=(data.get("lastName") or data.get("surname") or data.get("lastname") or "").strip(),
            middle_name=(data.get("middleName") or "").strip(),
        )

    def check_liveness(self, id_type: str, id_number: str, selfie_b64: str) -> LivenessResult:
        live = self._post("/api/v1/verification/api/liveliness_check/", {"image": selfie_b64})
        data = live.get("data") or {}
        pct = data.get("confidence_in_percentage")
        if pct is None and data.get("confidence") is not None:
            pct = float(data["confidence"]) * 100
        live_ok = live.get("response_code", "00") == "00" and pct is not None and float(pct) >= self._threshold

        path = "/api/v1/verification/api/bvn_w_face/" if id_type == "bvn" else "/api/v1/verification/api/nin_w_face/"
        face = (self._post(path, {"number": id_number, "image": selfie_b64}).get("data") or {}).get("face_data") or {}
        face_ok = bool(face.get("status")) and str(face.get("message", "")).lower() == "face match"
        return LivenessResult("approved" if live_ok and face_ok else "rejected", pct, face.get("confidence"))
