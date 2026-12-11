"""Chooses the KYC provider. KYC_PROVIDER=dojah|prembly, or auto: Prembly when its key is set, else Dojah."""
from app.config import get_settings
from app.services.dojah import DojahClient
from app.services.dojah import DojahError as KycError  # noqa: F401  (re-exported)
from app.services.prembly import PremblyClient

_client = None


def provider_name() -> str:
    s = get_settings()
    if s.kyc_provider in ("dojah", "prembly"):
        return s.kyc_provider
    return "prembly" if s.prembly_api_key else "dojah"


def get_kyc():
    global _client
    if _client is None:
        s = get_settings()
        if provider_name() == "prembly":
            _client = PremblyClient(s.prembly_base_url, s.prembly_api_key, s.kyc_liveness_threshold)
        else:
            _client = DojahClient(s.dojah_base_url, s.dojah_app_id, s.dojah_secret_key)
    return _client


def set_kyc(client) -> None:
    """Swap the client (tests)."""
    global _client
    _client = client
