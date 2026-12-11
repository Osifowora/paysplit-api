"""Dojah KYC client (sandbox): BVN/NIN lookup, selfie match and liveness."""
import logging

import httpx

from app.config import get_settings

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


_client: DojahClient | None = None


def get_dojah() -> DojahClient:
    global _client
    if _client is None:
        s = get_settings()
        _client = DojahClient(s.dojah_base_url, s.dojah_app_id, s.dojah_secret_key)
    return _client


def set_dojah(client) -> None:
    global _client
    _client = client


def names_from_entity(entity: dict) -> tuple[str, str]:
    """BVN uses first_name/last_name; NIN selfie uses firstname/surname."""
    first = entity.get("first_name") or entity.get("firstname") or ""
    last = entity.get("last_name") or entity.get("surname") or ""
    return first.strip(), last.strip()


def names_match(full_name: str, first: str, last: str) -> bool:
    tokens = {t.lower() for t in full_name.replace("-", " ").split()}
    return bool(first and last) and first.lower() in tokens and last.lower() in tokens
