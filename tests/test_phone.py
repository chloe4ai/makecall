import pytest

from makecall.phone import NumberRejected, normalize, validate

US = ("+1",)


@pytest.mark.parametrize(
    "raw",
    ["(415) 555-0100", "415.555.0100", "1 415 555 0100", "+1 415 555 0100", "+14155550100"],
)
def test_normalizes_us_formats(raw):
    assert normalize(raw) == "+14155550100"


@pytest.mark.parametrize(
    "raw, why",
    [
        ("", "empty"),
        ("555-0100", "country code"),
        ("+44 20 7946 0958", "outside the allowed"),
        ("+1 900 555 0100", "premium"),
        ("+1 976 555 0100", "premium"),
        ("+1 911 555 0100", "service codes"),
        ("+1 415 411 0100", "service codes"),
        ("+1 115 555 0100", "not a dialable"),
        ("+1 415 055 0100", "not a dialable"),
    ],
)
def test_rejects(raw, why):
    with pytest.raises(NumberRejected, match=why):
        validate(raw, US)


def test_other_prefix_allowed_when_configured():
    assert validate("+44 20 7946 0958", ("+1", "+44")) == "+442079460958"
