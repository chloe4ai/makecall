"""Destination-number checks. A number that fails here never reaches Twilio."""

from __future__ import annotations

import re


class NumberRejected(ValueError):
    pass


# NANP area codes that are premium-rate or otherwise not something an
# assistant should be dialing on its own.
_BLOCKED_NANP_AREA_CODES = {"900", "976"}


def normalize(raw: str) -> str:
    """Return the number in E.164 form, or raise NumberRejected.

    Accepts common US formatting: "(415) 555-0100", "415.555.0100",
    "1 415 555 0100", "+14155550100". Anything without a country code is
    assumed to be North American.
    """
    s = raw.strip()
    if not s:
        raise NumberRejected("empty number")
    plus = s.startswith("+")
    digits = re.sub(r"\D", "", s)
    if not digits:
        raise NumberRejected("no digits in number")
    if plus:
        e164 = "+" + digits
    elif len(digits) == 10:
        e164 = "+1" + digits
    elif len(digits) == 11 and digits.startswith("1"):
        e164 = "+" + digits
    else:
        raise NumberRejected("include the country code, e.g. +1 415 555 0100")
    if not re.fullmatch(r"\+[1-9]\d{6,14}", e164):
        raise NumberRejected("not a valid E.164 number")
    return e164


def check_allowed(e164: str, allowed_prefixes: tuple[str, ...]) -> None:
    if not any(e164.startswith(p) for p in allowed_prefixes):
        raise NumberRejected(
            f"destination {e164} is outside the allowed prefixes {', '.join(allowed_prefixes)}"
        )
    if e164.startswith("+1"):
        national = e164[2:]
        if len(national) != 10:
            raise NumberRejected("North American numbers have 10 digits after +1")
        area, exchange = national[:3], national[3:6]
        if area[0] in "01" or exchange[0] in "01":
            raise NumberRejected("not a dialable North American number")
        if area in _BLOCKED_NANP_AREA_CODES:
            raise NumberRejected(f"area code {area} is premium-rate and blocked")
        if area[1:] == "11" or exchange[1:] == "11":
            # N11 service codes (911, 411, 988-style routing) are never valid here.
            raise NumberRejected("service codes are blocked")


def validate(raw: str, allowed_prefixes: tuple[str, ...]) -> str:
    e164 = normalize(raw)
    check_allowed(e164, allowed_prefixes)
    return e164
