"""
E.164 phone number normalization and validation.

Ensures phone numbers are stored and compared consistently to avoid duplicates
across onboarding, reminders, Graphiti, and whitelists.
"""

import phonenumbers
from phonenumbers import NumberParseException, PhoneNumberFormat


def normalize_phone(phone: str, default_region: str = "AU") -> str | None:
    """
    Normalize a phone number to E.164 format.

    Args:
        phone: Raw phone input (e.g. "0412345678", "+61412345678", "61412345678")
        default_region: Region code for numbers without country code (e.g. "AU" for Australia)

    Returns:
        E.164 string (e.g. "+61412345678") or None if invalid
    """
    if not phone or not isinstance(phone, str):
        return None
    s = phone.strip()
    if not s:
        return None

    try:
        parsed = phonenumbers.parse(s, default_region)
    except NumberParseException:
        return None

    if not phonenumbers.is_valid_number(parsed):
        return None

    return phonenumbers.format_number(parsed, PhoneNumberFormat.E164)
