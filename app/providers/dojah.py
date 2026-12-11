"""Dojah (sandbox): the HTTP client, and the adapter that puts it behind the VerificationProvider port."""
import logging

import httpx

from app.providers.base import IdentityRecord, LivenessResult, ProviderError

log = logging.getLogger("paysplit.dojah")


class DojahError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"{status}: {message}")
        self.status = status
        self.message = message


def _strip_data_uri(image_b64: str) -> str:
    return image_b64.split(",", 1)[1] if image_b64.startswith("data:") else image_b64


class DojahClient:
    def __init__(self, base_url: str, app_id: str, secret_key: str, timeout: float = 30.0, transport=None):
        # Dojah wants the secret key as-is in Authorization (no "Bearer").
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"),
            timeout=timeout,
            transport=transport,
            headers={"AppId": app_id, "Authorization": secret_key, "Accept": "application/json"},
        )

    def _call(self, method: str, path: str, **kwargs) -> dict:
        try:
            resp = self._http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise DojahError(0, f"network error: {exc}") from exc
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if not resp.is_success:
            raise DojahError(resp.status_code, str(body.get("error") or resp.text[:200]))
        return body.get("entity") or {}

    def lookup_bvn(self, bvn: str) -> dict:
        return self._call("GET", "/api/v1/kyc/bvn/full", params={"bvn": bvn})

    def lookup_nin(self, nin: str) -> dict:
        return self._call("GET", "/api/v1/kyc/nin", params={"nin": nin})

    def verify_selfie(self, id_type: str, id_number: str, selfie_b64: str, threshold: int) -> dict:
        path = "/api/v1/kyc/bvn/verify" if id_type == "bvn" else "/api/v1/kyc/nin/verify"
        body = {id_type: id_number, "selfie_image": _strip_data_uri(selfie_b64), "threshold": threshold}
        return self._call("POST", path, json=body)

    def liveness(self, image_b64: str) -> dict:
        return self._call("POST", "/api/v1/ml/liveness", json={"image": _strip_data_uri(image_b64)})


class DojahVerificationProvider:
    """Nigeria: BVN/NIN lookup, plus selfie liveness and a face match against the registry photo."""

    name = "dojah"
    country = "NG"

    def __init__(self, client: DojahClient, selfie_threshold: int = 80):
        self._c = client
        self._threshold = selfie_threshold

    def _call(self, fn, *args):
        try:
            return fn(*args)
        except DojahError as e:
            code = "not_found" if e.status in (400, 404, 422) else "provider_error"
            raise ProviderError(e.status, code, e.message, retryable=e.status == 0 or e.status >= 500) from e

    def lookup_identity(self, id_type: str, id_number: str) -> IdentityRecord:
        entity = self._call(self._c.lookup_bvn if id_type == "bvn" else self._c.lookup_nin, id_number)
        first = (entity.get("first_name") or entity.get("firstname") or "").strip()
        last = (entity.get("last_name") or entity.get("surname") or "").strip()
        if not (first or last):
            raise ProviderError(404, "not_found", "No identity record returned")
        return IdentityRecord(first, last, (entity.get("middle_name") or "").strip())

    def check_liveness(self, id_type: str, id_number: str, selfie_b64: str) -> LivenessResult:
        live = (self._call(self._c.liveness, selfie_b64).get("liveness") or {})
        match = (self._call(self._c.verify_selfie, id_type, id_number, selfie_b64, self._threshold)
                 .get("selfie_verification") or {})
        passed = bool(live.get("liveness_check")) and bool(match.get("match"))
        return LivenessResult("approved" if passed else "rejected", live.get("liveness_probability"),
                              match.get("confidence_value"))
