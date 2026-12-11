"""Prembly (formerly IdentityPass) KYC client: BVN/NIN lookup, face match and passive liveness.

Results are returned in the same shape as the Dojah client, so the KYC flow doesn't care which
provider is configured. Sandbox and live share one base URL; the key (test_sk_ / live_sk_) decides.
Prembly answers HTTP 200 even when a record isn't found: success is response_code "00".
"""
import httpx

from app.services.dojah import DojahError as KycError


class PremblyClient:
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
            raise KycError(0, f"network error: {exc}") from exc
        try:
            payload = resp.json()
        except ValueError:
            payload = {}
        if not resp.is_success:
            raise KycError(resp.status_code, str(payload.get("detail") or payload.get("message") or resp.text[:200]))
        return payload

    def _lookup(self, path: str, number: str) -> dict:
        payload = self._post(path, {"number": number})
        if payload.get("response_code") != "00" or not payload.get("status"):
            raise KycError(404, str(payload.get("message") or "record not found"))
        data = payload.get("data") or {}
        return {"first_name": data.get("firstName") or data.get("firstname") or "",
                "last_name": data.get("lastName") or data.get("surname") or data.get("lastname") or ""}

    def lookup_bvn(self, bvn: str) -> dict:
        return self._lookup("/api/v1/verification/api/bvn_basic/", bvn)

    def lookup_nin(self, nin: str) -> dict:
        return self._lookup("/api/v1/verification/api/nin_basic/", nin)

    def verify_selfie(self, id_type: str, id_number: str, selfie_b64: str, threshold: int) -> dict:
        path = "/api/v1/verification/api/bvn_w_face/" if id_type == "bvn" else "/api/v1/verification/api/nin_w_face/"
        payload = self._post(path, {"number": id_number, "image": selfie_b64})
        face = (payload.get("data") or {}).get("face_data") or {}
        matched = (payload.get("response_code") == "00" and bool(face.get("status"))
                   and str(face.get("message", "")).lower() == "face match")
        return {"selfie_verification": {"match": matched, "confidence_value": face.get("confidence")}}

    def liveness(self, image_b64: str) -> dict:
        payload = self._post("/api/v1/verification/api/liveliness_check/", {"image": image_b64})
        data = payload.get("data") or {}
        pct = data.get("confidence_in_percentage")
        if pct is None and data.get("confidence") is not None:
            pct = float(data["confidence"]) * 100
        passed = payload.get("response_code", "00") == "00" and pct is not None and float(pct) >= self._threshold
        return {"liveness": {"liveness_check": passed, "liveness_probability": pct}}
