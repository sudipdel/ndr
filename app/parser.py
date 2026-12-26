
"""
Dellivery NDR Rescue - Deterministic Message Parser

Responsibilities:
1. Extract re-attempt dates using IST.
2. Extract morning, afternoon and evening slots.
3. Reject Sundays and dates beyond 3 days.
4. Extract valid and invalid Indian pincodes.
5. Extract address line1 and landmarks.
6. Check pincode serviceability through the TMS.
7. Handle invalid pincodes safely.

IMPORTANT:
Customer addresses are processed locally using Python.
They must NEVER be sent to an external LLM.
"""

import re
import unicodedata

from datetime import date, datetime, timedelta, timezone


# ============================================================
# 1. TIMEZONE
# ============================================================

IST = timezone(timedelta(hours=5, minutes=30))


# ============================================================
# 2. DATE PATTERNS
# ============================================================

# Longer phrases are checked before shorter phrases.
# Example: "day after tomorrow" must take priority over
# the word "tomorrow" contained inside it.

DAY_PATTERNS = [
    (
        2,
        (
            "day after tomorrow",
            "parso",
            "parson",
            "परसों",
            "நாளை மறுநாள்",
        ),
    ),
    (
        1,
        (
            "tomorrow",
            "kal",
            "कल",
            "நாளை",
        ),
    ),
    (
        0,
        (
            "today",
            "aaj",
            "आज",
            "இன்று",
        ),
    ),
]


# Explicit future-duration expressions.

_FUTURE_DURATION_PATTERNS = [
    (
        re.compile(
            r"(?<![A-Za-z0-9])(?:in|after)\s+(\d{1,2})\s+days?",
            re.IGNORECASE,
        ),
        1,
    ),
    (
        re.compile(
            r"(?<!\d)(\d{1,2})\s+days?\s+(?:later|from now|ahead)",
            re.IGNORECASE,
        ),
        1,
    ),
    (
        re.compile(
            r"(?<!\d)(\d{1,2})\s+(?:din|दिन)\s+(?:baad|बाद)",
            re.IGNORECASE,
        ),
        1,
    ),
    (
        re.compile(
            r"(?<![A-Za-z])teen\s+din\s+baad",
            re.IGNORECASE,
        ),
        0,
    ),
    (
        re.compile(
            r"(?<!\d)(\d{1,2})\s*நாட்களுக்கு\s*(?:பிறகு|பின்)"
        ),
        1,
    ),
]


# ============================================================
# 3. TIME-SLOT PATTERNS
# ============================================================

SLOT_PATTERNS = [
    (
        "morning",
        ("morning", "morn", "mrng", "subah", "subhah", "subha", "subh", "savere", "सुबह", "காலை"),
    ),
    (
        "afternoon",
        ("afternoon", "aft", "dopahar", "dopehar", "dophr", "duphar", "दोपहर", "மதியம்"),
    ),
    (
        "evening",
        ("evening", "eve", "evng", "shaam", "sham", "shyam", "शाम", "மாலை"),
    ),
]


_SLOT_NEGATION_WORDS = (
    "not",
    "no",
    "nahi",
    "nahin",
    "नहीं",
    "मत",
    "வேண்டாம்",
    "இல்லை",
)


# ============================================================
# 4. DATE VALIDATION
# ============================================================

_SUNDAY_TERMS = (
    "sunday",
    "ravivar",
    "रविवार",
    "ஞாயிறு",
)

_OUT_OF_RANGE_TERMS = (
    "next week",
    "agle hafte",
    "अगले हफ्ते",
    "அடுத்த வாரம்",
)


# ============================================================
# 5. PINCODE PATTERNS
# ============================================================

_PIN_LABEL_RE = re.compile(
    r"(?<!\w)"
    r"(?:pincode|pin\s*code|pin|पिनकोड|पिन|பின்கோடு)"
    r"\s*[:\-]?\s*"
    r"(?P<digits>\d{3,12})"
    r"(?!\d)",
    re.IGNORECASE,
)

_SIX_DIGIT_RE = re.compile(
    r"(?<!\d)(\d{6})(?!\d)"
)

_INVALID_PIN_RE = re.compile(
    r"(?<!\d)(\d{5}|\d{7,12})(?!\d)"
)


# ============================================================
# 6. ADDRESS PREFIX
# ============================================================

_PREAMBLE_RE = re.compile(
    r"^\s*(?:"
    r"the address is wrong\.?\s*it is|"
    r"house no is missing\.?\s*full address:|"
    r"address galat hai\.?|"
    r"ghar ka number missing tha\.?|"
    r"पता गलत है।?|"
    r"முகவரி தவறு\.?"
    r")\s*",
    re.IGNORECASE,
)


# ============================================================
# 7. LANDMARK PATTERNS
# ============================================================

_LANDMARK_PATTERNS = (

    # Example: Flat 302, Shanti Apartments, near SBI ATM
    re.compile(
        r"^(.*?)(?:,\s*|\s+)(?:near|landmark)\s+([^,]+?)$",
        re.IGNORECASE,
    ),

    # Example: Shanti Apartments, Reliance Fresh ke paas
    re.compile(
        r"^(.*?)(?:,\s*|\s+)([^,]+?)\s+"
        r"(?:ke\s+paas|के\s*पास|அருகில்)\s*$",
        re.IGNORECASE,
    ),

    # Standalone landmark: Near SBI ATM
    re.compile(
        r"^(?:near|landmark)\s+([^,]+?)$",
        re.IGNORECASE,
    ),

    # Standalone landmark: SBI ATM ke paas
    re.compile(
        r"^([^,]+?)\s+(?:ke\s+paas|के\s*पास|அருகில்)\s*$",
        re.IGNORECASE,
    ),
)


# ============================================================
# 8. TEXT NORMALIZATION
# ============================================================

def _ascii_digits(text: str) -> str:
    """Convert Unicode decimal digits into ASCII digits."""

    result = []

    for char in text:
        if char.isdecimal():
            result.append(str(unicodedata.decimal(char)))
        else:
            result.append(char)

    return "".join(result)


def _norm(text: str) -> str:
    """
    Normalize text for matching.

    Preserve:
    - Indic combining marks.
    - Hindi and Tamil characters.
    - Numbers.
    - Apostrophes and punctuation needed for context.
    """

    text = unicodedata.normalize(
        "NFC",
        text.casefold(),
    )

    text = text.replace("’", "'").replace("‘", "'")
    text = _ascii_digits(text)

    cleaned = []

    for char in text:

        category = unicodedata.category(char)

        if (
            char.isalnum()
            or category.startswith("M")
            or char.isspace()
            or char in "_,';:.!?"
        ):
            cleaned.append(char)
        else:
            cleaned.append(" ")

    return re.sub(
        r"\s+",
        " ",
        "".join(cleaned),
    ).strip()


def _is_word_character(char: str) -> bool:
    """Unicode-aware word boundary check."""

    category = unicodedata.category(char)

    return (
        char == "_"
        or category.startswith("L")
        or category.startswith("M")
        or category.startswith("N")
    )


def _find_term_spans(text: str, term: str) -> list[tuple[int, int]]:
    """
    Find a complete phrase without matching inside longer words.

    Works with English, Hindi and Tamil.
    """

    normalized_term = _norm(term)

    if not normalized_term:
        return []

    escaped = r"\s+".join(
        re.escape(part)
        for part in normalized_term.split()
    )

    pattern = re.compile(
        escaped,
        re.IGNORECASE,
    )

    spans = []

    for match in pattern.finditer(text):

        start, end = match.span()

        left_ok = (
            start == 0
            or not _is_word_character(text[start - 1])
        )

        right_ok = (
            end == len(text)
            or not _is_word_character(text[end])
        )

        if left_ok and right_ok:
            spans.append((start, end))

    return spans


def _has_term(text: str, term: str) -> bool:
    return bool(_find_term_spans(text, term))


# ============================================================
# 9. EXTRACT DATE CANDIDATES
# ============================================================

def _get_day_candidates(norm_text: str) -> set[int]:
    """
    Extract date offsets.

    Suppresses shorter phrases contained inside longer phrases.

    Example:
    "day after tomorrow" -> 2, not {1, 2}.
    "நாளை மறுநாள்" -> 2, not {1, 2}.

    Separate conflicting expressions remain ambiguous.
    """

    matches = []

    for offset, terms in DAY_PATTERNS:

        for term in terms:

            for start, end in _find_term_spans(
                norm_text,
                term,
            ):
                matches.append((start, end, offset))

    filtered = []

    for start, end, offset in matches:

        contained_in_longer_phrase = any(
            other_start <= start
            and other_end >= end
            and other_end - other_start > end - start

            for other_start, other_end, other_offset in matches
        )

        if not contained_in_longer_phrase:
            filtered.append(offset)

    return set(filtered)


def _get_future_offsets(norm_text: str) -> set[int]:
    """Extract explicit future durations, excluding historical references."""

    offsets = set()

    for pattern, group in _FUTURE_DURATION_PATTERNS:

        for match in pattern.finditer(norm_text):

            if group == 0:
                offsets.add(3)
            else:
                offsets.add(int(match.group(group)))

    return offsets


# ============================================================
# 10. TIME-SLOT NEGATION
# ============================================================

def _is_negated_slot(
    text: str,
    start: int,
    end: int,
) -> bool:
    """
    Detect a negated time slot.

    Supported examples:

    - not morning
    - don't want morning
    - morning nahi
    - subah nahi
    - காலை வேண்டாம்

    Punctuation helps distinguish:
    "morning, not evening"

    Here morning is positive and evening is negative.
    """

    before = text[max(0, start - 50):start]
    after = text[end:min(len(text), end + 45)]

    negation = "|".join(
        re.escape(word)
        for word in _SLOT_NEGATION_WORDS
    )

    # Negation immediately before the selected slot.
    before_patterns = (
        rf"(?:{negation})\s+(?:(?:in|the|during|for|slot)\s+)*$",
        r"(?:don't|dont|do not)\s+(?:want|need)\s+(?:(?:the|a)\s+)?$",
        r"(?:avoid|skip)\s+$",
    )

    for pattern in before_patterns:

        if re.search(pattern, before, re.IGNORECASE):
            return True

    # Negation immediately after the selected slot.
    # A comma before the negator starts a new clause and is
    # deliberately not treated as post-negation.
    after_patterns = (
        rf"^\s+(?:{negation})(?=$|[\s,;:.!?])",
        rf"^\s+(?:is|are)\s+(?:{negation})(?=$|[\s,;:.!?])",
    )

    for pattern in after_patterns:

        if re.search(pattern, after, re.IGNORECASE):
            return True

    return False


def _extract_slot(norm_text: str) -> str | None:
    """
    Return one unambiguous positive slot.

    Returns None if:
    - No slot was provided.
    - Multiple positive slots were provided.
    - The same slot was both accepted and rejected.

    The agent should ask for clarification when None is returned.
    """

    states = {
        "morning": set(),
        "afternoon": set(),
        "evening": set(),
    }

    for slot_name, terms in SLOT_PATTERNS:

        for term in terms:

            for start, end in _find_term_spans(
                norm_text,
                term,
            ):

                states[slot_name].add(
                    _is_negated_slot(
                        norm_text,
                        start,
                        end,
                    )
                )

    # A slot mentioned both positively and negatively is
    # ambiguous.
    if any(len(values) > 1 for values in states.values()):
        return None

    positive_slots = [
        slot
        for slot, values in states.items()
        if values == {False}
    ]

    if len(positive_slots) == 1:
        return positive_slots[0]

    return None


# ============================================================
# 11. RE-ATTEMPT PARSER
# ============================================================

def _empty_reattempt_result(
    slot: str | None = None,
    day_offset: int | None = None,
    error: str | None = None,
) -> dict:

    return {
        "day_offset": day_offset,
        "date": None,
        "slot": slot,
        "error": error,
    }


def parse_reattempt(
    text: str,
    today: date | None = None,
) -> dict:
    """
    Extract date and slot for a re-attempt.

    Allowed date range:
    Today through three days ahead.

    Sunday is never permitted.

    "Kal" is treated as tomorrow.
    The agent must confirm the interpreted date before writing.
    """

    if not isinstance(text, str) or not text.strip():
        return _empty_reattempt_result()

    if today is None:
        today = datetime.now(IST).date()

    norm = _norm(text)

    # Extract the requested slot.
    slot = _extract_slot(norm)

    # Reject explicit next-week requests.
    if any(
        _has_term(norm, term)
        for term in _OUT_OF_RANGE_TERMS
    ):
        return _empty_reattempt_result(
            slot=slot,
            error="out_of_range",
        )

    # Collect named date expressions and numeric durations.
    candidates = _get_day_candidates(norm)

    candidates.update(
        _get_future_offsets(norm)
    )

    # Reject dates beyond the allowed range.
    if any(offset > 3 or offset < 0 for offset in candidates):

        return _empty_reattempt_result(
            slot=slot,
            day_offset=max(candidates),
            error="out_of_range",
        )

    # Different date expressions must not be guessed.
    if len(candidates) > 1:
        return _empty_reattempt_result(slot=slot)

    # Explicit Sunday request.
    if any(
        _has_term(norm, term)
        for term in _SUNDAY_TERMS
    ):
        return _empty_reattempt_result(
            slot=slot,
            error="sunday",
        )

    if not candidates:
        return _empty_reattempt_result(slot=slot)

    day_offset = next(iter(candidates))

    target_date = today + timedelta(days=day_offset)

    # Never schedule Sunday.
    if target_date.weekday() == 6:

        return {
            "day_offset": day_offset,
            "date": target_date.isoformat(),
            "slot": slot,
            "error": "sunday",
        }

    return {
        "day_offset": day_offset,
        "date": target_date.isoformat(),
        "slot": slot,
        "error": None,
    }


# ============================================================
# 12. PINCODE EXTRACTION
# ============================================================

def _find_pincode(
    text: str,
) -> tuple[str | None, str | None, tuple[int, int] | None]:
    """
    Return:

    valid_pincode
    invalid_candidate
    removable_span

    Unlabelled 4-digit numbers are preserved because they may
    be house numbers.

    Explicitly labelled invalid pincodes can be removed from
    address text.
    """

    text = _ascii_digits(text)

    # Explicit pincode label has priority.
    labelled = _PIN_LABEL_RE.search(text)

    if labelled:

        digits = labelled.group("digits")

        if len(digits) == 6:
            return digits, None, labelled.span()

        return None, digits, labelled.span()

    # Search for an unlabelled valid six-digit pincode.
    valid_match = _SIX_DIGIT_RE.search(text)

    if valid_match:

        return (
            valid_match.group(1),
            None,
            valid_match.span(),
        )

    # Search for invalid candidates.
    invalid_match = _INVALID_PIN_RE.search(text)

    if invalid_match:

        return (
            None,
            invalid_match.group(1),
            None,
        )

    return None, None, None


def parse_pincode(
    text: str,
) -> tuple[str | None, str | None]:
    """
    Return (valid_pincode, invalid_candidate).

    Examples:
    Pincode 560038 -> ("560038", None)
    Pincode 41102  -> (None, "41102")
    Sorry 411021   -> ("411021", None)
    """

    if not isinstance(text, str) or not text:
        return None, None

    valid, invalid, _ = _find_pincode(text)

    return valid, invalid


# ============================================================
# 13. ADDRESS PREAMBLE
# ============================================================

def _remove_address_preamble(text: str) -> str:

    return _PREAMBLE_RE.sub(
        "",
        text.strip(),
    )


# ============================================================
# 14. ADDRESS AND LANDMARK EXTRACTION
# ============================================================

def parse_address(text: str) -> dict:
    """
    Extract:

    - line1
    - landmark
    - pincode
    - invalid_pincode

    Processing is entirely local using Python.

    Four-digit house numbers are not treated as pincodes.
    """

    empty_result = {
        "line1": None,
        "landmark": None,
        "pincode": None,
        "invalid_pincode": None,
    }

    if not isinstance(text, str) or not text.strip():
        return empty_result

    # Always remove the preamble before locating pincode spans,
    # so that indexes remain correct.
    body = _remove_address_preamble(text)

    pincode, invalid_pincode, removable_span = _find_pincode(body)

    # Remove only a clearly identified pincode expression.
    if removable_span:

        start, end = removable_span

        body = (
            body[:start]
            + " "
            + body[end:]
        )
    elif invalid_pincode:
    # Remove an unlabelled trailing invalid pincode,
    # such as ", 40002", without removing an embedded number.
     body = re.sub(
        rf"(?:,\s*|\s+){re.escape(invalid_pincode)}\s*$",
        "",
        body,
    )

    body = body.strip(" ,.\t\n")

    landmark = None
    line1 = body

    for pattern in _LANDMARK_PATTERNS:

        match = pattern.match(body)

        if not match:
            continue

        if match.lastindex == 2:

            line1 = match.group(1).strip(" ,.")

            landmark = match.group(2).strip(" ,.")

        else:

            line1 = None

            landmark = match.group(1).strip(" ,.")

        break

    return {
        "line1": line1 or None,
        "landmark": landmark or None,
        "pincode": pincode,
        "invalid_pincode": invalid_pincode,
    }


# ============================================================
# 15. TMS PINCODE SERVICEABILITY
# ============================================================

def check_pincode_serviceable(
    tms_client,
    pincode: str,
) -> dict:
    """
    Safely call tms.pincode().

    Invalid format:
        ValueError is caught and classified as invalid_pincode.

    Valid but unserved:
        not_serviceable.

    Network/TMS errors:
        Propagate to the application so temporary outages
        are not mistaken for invalid customer pincodes.
    """

    try:

        result = tms_client.pincode(
            str(pincode).strip()
        )

    except ValueError:

        return {
            "valid": False,
            "serviceable": False,
            "error": "invalid_pincode",
        }

    if not isinstance(result, dict):

        return {
            "valid": False,
            "serviceable": False,
            "error": "invalid_response",
        }

    valid = result.get("valid") is True
    serviceable = result.get("serviceable") is True

    if not valid:
        error = "invalid_pincode"

    elif not serviceable:
        error = "not_serviceable"

    else:
        error = None

    return {
        "valid": valid,
        "serviceable": serviceable,
        "error": error,
    }
