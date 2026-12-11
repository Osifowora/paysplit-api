"""Country configuration: phone format, identity documents, extra KYC fields and liveness, per jurisdiction.

The onboarding flow reads this to show only the fields a country needs (PRD FR-03/FR-04, 11.4). A country
can be configured before it launches: `verification_available` is true only where a verification adapter
is registered (app/providers/registry.py), and identity checks elsewhere answer `unsupported_region`.
"""
import re
from dataclasses import dataclass, field


@dataclass(frozen=True)
class IdDocument:
    id_type: str
    label: str
    pattern: str
    hint: str


@dataclass(frozen=True)
class Region:
    code: str
    name: str
    currency: str
    dial_code: str
    national_phone: str  # regex for the national number, without the dial code or leading 0
    id_documents: tuple[IdDocument, ...]
    extra_fields: tuple[str, ...] = field(default_factory=tuple)  # e.g. date_of_birth, residential_address
    liveness: str = "required"  # required | optional (raises limits)
    verification_available: bool = False


REGIONS: dict[str, Region] = {
    "NG": Region("NG", "Nigeria", "NGN", "+234", r"[789][01]\d{8}",
                 (IdDocument("bvn", "BVN", r"^\d{11}$", "11-digit Bank Verification Number"),
                  IdDocument("nin", "NIN", r"^\d{11}$", "11-digit National Identification Number")),
                 liveness="optional", verification_available=True),
    "GH": Region("GH", "Ghana", "GHS", "+233", r"[235]\d{8}",
                 (IdDocument("ghana_card", "Ghana Card", r"^GHA-\d{9}-\d$", "GHA-XXXXXXXXX-X"),),
                 ("date_of_birth",)),
    "KE": Region("KE", "Kenya", "KES", "+254", r"[17]\d{8}",
                 (IdDocument("national_id", "National ID", r"^\d{7,8}$", "7 or 8 digits"),),
                 ("date_of_birth",)),
    "GB": Region("GB", "United Kingdom", "GBP", "+44", r"7\d{9}",
                 (IdDocument("passport", "Passport", r"^[A-Z0-9]{9}$", "9 characters"),
                  IdDocument("driving_licence", "Driving licence", r"^[A-Z0-9]{16}$", "16 characters")),
                 ("legal_name", "date_of_birth", "residential_address", "document_capture")),
}


def normalise_phone(country: str, phone: str) -> str:
    """Return the number in international form (+2348012345678) or raise ValueError."""
    region = REGIONS.get(country.upper())
    if region is None:
        raise ValueError(f"Unsupported country {country}")
    digits = re.sub(r"[\s\-()]", "", phone)
    dial = region.dial_code.lstrip("+")
    if digits.startswith("+"):
        digits = digits[1:]
        if not digits.startswith(dial):
            raise ValueError(f"A {region.name} number starts with {region.dial_code}")
        national = digits[len(dial):]
    elif digits.startswith(dial) and len(digits) > len(dial) + 7:
        national = digits[len(dial):]
    else:
        national = digits[1:] if digits.startswith("0") else digits
    if not re.fullmatch(region.national_phone, national):
        raise ValueError(f"That is not a valid {region.name} mobile number")
    return f"{region.dial_code}{national}"
