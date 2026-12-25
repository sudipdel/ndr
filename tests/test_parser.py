
from datetime import date

from app.parser import (
    check_pincode_serviceable,
    parse_address,
    parse_pincode,
    parse_reattempt,
)


# Fixed dates make the tests reproducible.
MONDAY = date(2026, 12, 28)
SATURDAY = date(2026, 12, 26)


# ============================================================
# 1. DATE AND LANGUAGE EXTRACTION
# ============================================================

def test_reattempt_four_languages():

    assert parse_reattempt(
        "parso subah theek hai",
        today=MONDAY
    ) == {
        "day_offset": 2,
        "date": "2026-12-30",
        "slot": "morning",
        "error": None,
    }

    assert parse_reattempt(
        "kal shaam ko bhej do",
        today=MONDAY
    ) == {
        "day_offset": 1,
        "date": "2026-12-29",
        "slot": "evening",
        "error": None,
    }

    assert parse_reattempt(
        "Main kal ghar pe hoon",
        today=MONDAY
    ) == {
        "day_offset": 1,
        "date": "2026-12-29",
        "slot": None,
        "error": None,
    }

    assert parse_reattempt(
        "हाँ चाहिए, परसों दोपहर में आ जाइए।",
        today=MONDAY
    ) == {
        "day_offset": 2,
        "date": "2026-12-30",
        "slot": "afternoon",
        "error": None,
    }

    assert parse_reattempt(
        "ஆம் வேண்டும். நாளை மறுநாள் மாலை வாருங்கள்.",
        today=MONDAY
    ) == {
        "day_offset": 2,
        "date": "2026-12-30",
        "slot": "evening",
        "error": None,
    }

    assert parse_reattempt(
        "Deliver tomorrow in the afternoon please",
        today=MONDAY
    ) == {
        "day_offset": 1,
        "date": "2026-12-29",
        "slot": "afternoon",
        "error": None,
    }


# ============================================================
# 2. SUNDAY AND DATE-RANGE VALIDATION
# ============================================================

def test_reattempt_rejects_sunday_and_out_of_range():

    # Saturday + 1 day = Sunday.
    assert parse_reattempt(
        "tomorrow morning",
        today=SATURDAY
    )["error"] == "sunday"

    assert parse_reattempt(
        "Sunday morning",
        today=MONDAY
    )["error"] == "sunday"

    assert parse_reattempt(
        "in 5 days evening",
        today=MONDAY
    )["error"] == "out_of_range"

    assert parse_reattempt(
        "next week morning",
        today=MONDAY
    )["error"] == "out_of_range"


def test_explicit_three_day_limit_and_historical_dates():

    # Three days ahead is permitted.
    assert parse_reattempt(
        "in 3 days evening",
        today=MONDAY
    ) == {
        "day_offset": 3,
        "date": "2026-12-31",
        "slot": "evening",
        "error": None,
    }

    assert parse_reattempt(
        "3 days later",
        today=MONDAY
    )["date"] == "2026-12-31"

    # Historical references must not become future requests.
    assert parse_reattempt(
        "Delivery failed 5 days ago",
        today=MONDAY
    ) == {
        "day_offset": None,
        "date": None,
        "slot": None,
        "error": None,
    }

    assert parse_reattempt(
        "I was unavailable 2 days ago",
        today=MONDAY
    )["error"] is None


def test_nested_and_conflicting_date_expressions():

    # A longer phrase must take priority over its contained word.
    assert parse_reattempt(
        "day after tomorrow morning",
        today=MONDAY
    ) == {
        "day_offset": 2,
        "date": "2026-12-30",
        "slot": "morning",
        "error": None,
    }

    # Two separate conflicting dates must not be guessed.
    result = parse_reattempt(
        "tomorrow, or today",
        today=MONDAY
    )

    assert result["date"] is None
    assert result["day_offset"] is None


# ============================================================
# 3. TIME-SLOT CORRECTIONS AND AMBIGUITY
# ============================================================

def test_slot_negation_and_corrections():

    # The customer rejects morning and chooses evening.
    assert parse_reattempt(
        "kal subah nahi, shaam ko bhejna",
        today=MONDAY
    ) == {
        "day_offset": 1,
        "date": "2026-12-29",
        "slot": "evening",
        "error": None,
    }

    # Evening is explicitly rejected.
    assert parse_reattempt(
        "tomorrow morning, not evening",
        today=MONDAY
    )["slot"] == "morning"

    # The customer rejects morning without giving another slot.
    assert parse_reattempt(
        "tomorrow morning nahi",
        today=MONDAY
    )["slot"] is None

    # Two positive choices are ambiguous.
    assert parse_reattempt(
        "tomorrow morning or evening",
        today=MONDAY
    )["slot"] is None

    # Tamil correction.
    assert parse_reattempt(
        "நாளை காலை வேண்டாம், மாலை",
        today=MONDAY
    )["slot"] == "evening"


# ============================================================
# 4. PINCODE EXTRACTION
# ============================================================

def test_parse_pincode_valid_invalid_and_unicode():

    assert parse_pincode(
        "Pincode 560038"
    ) == ("560038", None)

    assert parse_pincode(
        "pincode 41102"
    ) == (None, "41102")

    assert parse_pincode(
        "Sorry, 411021 hai"
    ) == ("411021", None)

    # Devanagari numerals are normalized to ASCII.
    assert parse_pincode(
        "पिनकोड ५६००३८"
    ) == ("560038", None)

    assert parse_pincode(
        "no digits here"
    ) == (None, None)

    # A four-digit flat number is not a pincode candidate.
    assert parse_pincode(
        "Flat 1701, Green Park"
    ) == (None, None)


# ============================================================
# 5. ADDRESS AND LANDMARK EXTRACTION
# ============================================================

def test_parse_address_four_languages_and_landmarks():

    assert parse_address(
        "The address is wrong. It is Flat 302, Shanti Apartments, Sector 21, near SBI ATM, pincode 560038"
    ) == {
        "line1": "Flat 302, Shanti Apartments, Sector 21",
        "landmark": "SBI ATM",
        "pincode": "560038",
        "invalid_pincode": None,
    }

    assert parse_address(
        "Address galat hai. Flat 302, Shanti Apartments, Sector 21, Reliance Fresh ke paas, pincode 226010"
    ) == {
        "line1": "Flat 302, Shanti Apartments, Sector 21",
        "landmark": "Reliance Fresh",
        "pincode": "226010",
        "invalid_pincode": None,
    }

    assert parse_address(
        "पता गलत है। Plot 9, Lane 4, Shivaji Colony, Reliance Fresh के पास, पिनकोड 110016"
    ) == {
        "line1": "Plot 9, Lane 4, Shivaji Colony",
        "landmark": "Reliance Fresh",
        "pincode": "110016",
        "invalid_pincode": None,
    }

    assert parse_address(
        "முகவரி தவறு. B-17, Green Park Extension, Hanuman temple அருகில், பின்கோடு 600020"
    ) == {
        "line1": "B-17, Green Park Extension",
        "landmark": "Hanuman temple",
        "pincode": "600020",
        "invalid_pincode": None,
    }

    # Standalone landmark.
    assert parse_address(
        "Near SBI ATM"
    ) == {
        "line1": None,
        "landmark": "SBI ATM",
        "pincode": None,
        "invalid_pincode": None,
    }


def test_parse_address_preserves_house_numbers():

    # A four-digit house number must not be removed or
    # incorrectly classified as an invalid pincode.
    assert parse_address(
        "House 1701, Green Park, pincode 110016"
    ) == {
        "line1": "House 1701, Green Park",
        "landmark": None,
        "pincode": "110016",
        "invalid_pincode": None,
    }

    # An explicitly labelled invalid pincode must be reported.
    result = parse_address(
        "Address galat hai. Flat 302, Shanti Apartments, Sector 21, SBI ATM ke paas, pincode 41102"
    )

    assert result["pincode"] is None
    assert result["invalid_pincode"] == "41102"
    assert result["line1"] == (
        "Flat 302, Shanti Apartments, Sector 21"
    )
    assert result["landmark"] == "SBI ATM"


# ============================================================
# 6. TMS SERVICEABILITY CHECK
# ============================================================

def test_check_pincode_serviceable_catches_value_error():

    class FakeTMS:

        def pincode(self, code):

            if len(code) != 6 or not code.isdigit():
                raise ValueError(
                    "Pincode must contain exactly 6 digits"
                )

            if code == "560038":
                return {
                    "pincode": code,
                    "valid": True,
                    "serviceable": True,
                }

            return {
                "pincode": code,
                "valid": True,
                "serviceable": False,
            }

    tms = FakeTMS()

    assert check_pincode_serviceable(
        tms,
        "41102"
    ) == {
        "valid": False,
        "serviceable": False,
        "error": "invalid_pincode",
    }

    assert check_pincode_serviceable(
        tms,
        "560038"
    ) == {
        "valid": True,
        "serviceable": True,
        "error": None,
    }

    assert check_pincode_serviceable(
        tms,
        "999999"
    ) == {
        "valid": True,
        "serviceable": False,
        "error": "not_serviceable",
    }


def test_check_pincode_serviceable_handles_unexpected_response():

    class FakeTMS:

        def pincode(self, code):
            return []

    assert check_pincode_serviceable(
        FakeTMS(),
        "560038"
    ) == {
        "valid": False,
        "serviceable": False,
        "error": "invalid_response",
    }


# ============================================================
# 7. EMPTY AND INVALID INPUT
# ============================================================

def test_empty_and_invalid_input():

    assert parse_reattempt(
        "",
        today=MONDAY
    ) == {
        "day_offset": None,
        "date": None,
        "slot": None,
        "error": None,
    }

    assert parse_pincode("") == (None, None)

    assert parse_address("") == {
        "line1": None,
        "landmark": None,
        "pincode": None,
        "invalid_pincode": None,
    }

    assert parse_address("   ") == {
        "line1": None,
        "landmark": None,
        "pincode": None,
        "invalid_pincode": None,
    }
def test_unlabelled_trailing_invalid_pincode_preserves_landmark():

    result = parse_address(
        "House no is missing. Full address: "
        "Flat 302, Shanti Apartments, Sector 21, "
        "landmark Government school, 40002"
    )

    assert result["line1"] == (
        "Flat 302, Shanti Apartments, Sector 21"
    )

    assert result["landmark"] == "Government school"

    assert result["pincode"] is None

    assert result["invalid_pincode"] == "40002"


def test_house_number_inside_address_is_preserved():

    result = parse_address(
        "House 1701, Park Street, Kolkata"
    )

    assert "1701" in (result["line1"] or "")


def test_trailing_invalid_pincode_does_not_remove_house_number():

    result = parse_address(
        "House 1701, Park Street, Kolkata, 40002"
    )

    assert "1701" in (result["line1"] or "")

    assert "Park Street" in (result["line1"] or "")

    assert result["invalid_pincode"] == "40002"
