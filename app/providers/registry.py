"""Region router: chooses the adapter behind each port.

Verification is regional: the user's country picks the adapter (Nigeria today; an international
adapter such as Stripe Identity would register under its countries). Payments use one rail (HePaid,
NGN) for everyone. Tests swap adapters with the set_* functions.
"""
from app.config import get_settings
from app.providers.base import PaymentProvider, UnsupportedRegion, VerificationProvider
from app.providers.dojah import DojahClient, DojahVerificationProvider
from app.providers.hepaid import HePaidPaymentProvider, get_hepaid
from app.providers.prembly import PremblyVerificationProvider

_verification: dict[str, VerificationProvider] = {}
_verification_override: VerificationProvider | None = None


def nigeria_provider_name() -> str:
    s = get_settings()
    if s.kyc_provider in ("dojah", "prembly"):
        return s.kyc_provider
    return "prembly" if s.prembly_api_key else "dojah"


def _nigeria() -> VerificationProvider:
    s = get_settings()
    if nigeria_provider_name() == "prembly":
        return PremblyVerificationProvider(s.prembly_base_url, s.prembly_api_key, s.kyc_liveness_threshold)
    return DojahVerificationProvider(DojahClient(s.dojah_base_url, s.dojah_app_id, s.dojah_secret_key),
                                     s.kyc_selfie_threshold)


_REGIONS = {"NG": _nigeria}
SUPPORTED_COUNTRIES = tuple(_REGIONS)


def verification_provider(country: str = "NG") -> VerificationProvider:
    if _verification_override is not None:
        return _verification_override
    country = (country or "NG").upper()
    if country not in _REGIONS:
        raise UnsupportedRegion(country)
    if country not in _verification:
        _verification[country] = _REGIONS[country]()
    return _verification[country]


def payment_provider() -> PaymentProvider:
    # Built per call around the shared HTTP client, so tests can swap the client underneath.
    return HePaidPaymentProvider(get_hepaid())


def set_verification_provider(provider: VerificationProvider | None) -> None:
    """Swap the verification adapter (tests)."""
    global _verification_override
    _verification_override = provider
