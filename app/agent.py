"""
Dellivery NDR Rescue - Conversation State Machine

Connects:
    app/rules.py
    app/language.py
    app/parser.py

Responsibilities:
    1. Apply safety rules before intent parsing.
    2. Resolve supported conversation languages.
    3. Detect unsupported languages and hand off to staff.
    4. Collect reattempt date and time.
    5. Collect and validate updated addresses.
    6. Detect prepaid and RTO requests.
    7. Require explicit confirmation before shipment actions.
    8. Return proposed TMS writes to the backend.
    9. Wait for TMS success before sending success messages.
    10. Preserve conversation state safely.

IMPORTANT:
    This module never calls TMSClient.write().

    The backend must:
        - Persist the returned state.
        - Execute the returned TMS action.
        - Reuse the same idempotency key on retries.
        - Call complete_tms_write() after the result is known.

Python: 3.10+
"""

import re
import unicodedata

from copy import deepcopy
from datetime import date

from app.language import (
    SUPPORTED_LANGUAGES,
    normalize_language,
    render_template,
    resolve_language,
    is_short_acknowledgement,
)

from app.parser import (
    check_pincode_serviceable,
    parse_address,
    parse_pincode,
    parse_reattempt,
)

from app.rules import classify_safety


# ============================================================
# 1. CONVERSATION STATES
# ============================================================

TERMINAL_STATES = {
    "resolved",
    "opted_out",
    "closed",
    "handed_to_staff",
}

IGNORED_STATES = TERMINAL_STATES | {
    "human_takeover",
    "awaiting_write",
    "write_pending",
}


# ============================================================
# 2. AFFIRMATION AND NEGATION
# ============================================================

# Confirmation must be explicit.
# An affirmative word inside a longer sentence is insufficient.

_YES_TERMS = {
    "yes",
    "yes correct",
    "yes that's correct",
    "yes that is correct",
    "yes it is correct",
    "yes absolutely",
    "yep",
    "yup",
    "correct",
    "right",
    "ok",
    "okay",
    "sure",
    "confirm",
    "confirmed",
    "go ahead",
    "haan",
    "han",
    "ha",
    "sahi hai",
    "theek hai",
    "thik hai",
    "haan sahi hai",
    "हाँ",
    "हां",
    "सही है",
    "हाँ सही है",
    "ठीक है",
    "ஆம்",
    "ஆமாம்",
    "சரி",
    "ஆம் சரி",
}

_NO_TERMS = {
    "no",
    "nope",
    "wrong",
    "incorrect",
    "change",
    "not right",
    "nahi",
    "nahin",
    "galat",
    "galat hai",
    "badlo",
    "नहीं",
    "गलत",
    "गलत है",
    "இல்லை",
    "தவறு",
}

_NO_PREFIXES = (
    "no ",
    "no,",
    "nope ",
    "wrong ",
    "incorrect ",
    "not right",
    "nahi ",
    "nahin ",
    "galat ",
    "badlo",
    "नहीं",
    "गलत",
    "இல்லை",
    "தவறு",
)


def _norm(text: str) -> str:
    """Normalize text while preserving Indic combining marks."""

    if not isinstance(text, str):
        return ""

    text = unicodedata.normalize(
        "NFC",
        text.casefold(),
    )

    cleaned = []

    for char in text:

        category = unicodedata.category(char)

        if (
            char.isalnum()
            or category.startswith("M")
            or char.isspace()
            or char == "'"
        ):
            cleaned.append(char)

        else:
            cleaned.append(" ")

    return re.sub(
        r"\s+",
        " ",
        "".join(cleaned),
    ).strip()


def _matches_any(
    norm_text: str,
    terms: tuple[str, ...],
) -> bool:
    """
    Match exact words/phrases with boundaries for Latin text.

    Indic phrases use normalized substring matching.
    """

    if not norm_text:
        return False

    for term in terms:

        normalized_term = _norm(term)

        if not normalized_term:
            continue

        if all(ord(char) < 128 for char in normalized_term):

            pattern = (
                r"(?<!\w)"
                + re.escape(normalized_term).replace(
                    r"\ ",
                    r"\s+",
                )
                + r"(?!\w)"
            )

            if re.search(pattern, norm_text):
                return True

        elif normalized_term in norm_text:
            return True

    return False


def is_yes(text: str) -> bool:
    """Return True only for an unambiguous affirmative reply."""

    norm = _norm(text)

    if not norm:
        return False

    if is_no(text):
        return False

    return norm in {
        _norm(term)
        for term in _YES_TERMS
    }


def is_no(text: str) -> bool:
    """Detect explicit negative confirmations."""

    norm = _norm(text)

    if not norm:
        return False

    if norm in {
        _norm(term)
        for term in _NO_TERMS
    }:
        return True

    return norm.startswith(_NO_PREFIXES)


# ============================================================
# 3. INTENT VOCABULARY
# ============================================================

_PREPAID_TERMS = (
    "prepaid",
    "pay online",
    "payment link",
    "upi",
    "online payment",
    "online pay",
    "switch payment",
    "switch to online",
    "ऑनलाइन",
    "प्रीपेड",
    "यूपीआई",
    "ऑनलाइन भुगतान",
    "ஆன்லைன்",
    "ஆன்லைனில்",
    "செலுத்தலாமா",
    "ப்ரீபெய்ட்",
)

_RTO_TERMS = (
    "cancel",
    "cancel order",
    "return order",
    "rto",
    "never ordered",
    "don't want",
    "dont want",
    "do not want",
    "send it back",
    "nahi chahiye",
    "wapas",
    "order hi nahi",
    "रद्द",
    "वापस",
    "नहीं चाहिए",
    "ऑर्डर नहीं किया",
    "ரத்து",
    "திருப்பி",
    "வேண்டாம்",
    "ஆர்டர் செய்யவில்லை",
)

_ADDRESS_CUE_TERMS = (
    "address",
    "change address",
    "update address",
    "wrong address",
    "address wrong",
    "address is wrong",
    "address galat",
    "flat",
    "house",
    "plot",
    "apartment",
    "apartments",
    "sector",
    "lane",
    "road",
    "street",
    "colony",
    "block",
    "building",
    "landmark",
    "near",
    "pincode",
    "pin code",
    "पता",
    "मकान",
    "पिनकोड",
    "முகவரி",
    "பின்கோடு",
)

_ADDRESS_REQUEST_TERMS = (
    "change address",
    "update address",
    "wrong address",
    "address wrong",
    "address is wrong",
    "address galat",
    "address missing",
    "pata galat",
    "पता गलत",
    "முகவரி தவறு",
)

_ADDRESS_DETAIL_TERMS = (
    "flat",
    "house",
    "plot",
    "apartment",
    "apartments",
    "sector",
    "lane",
    "road",
    "street",
    "colony",
    "block",
    "building",
    "floor",
    "nagar",
    "town",
    "phase",
    "extension",
    "society",
    "residency",
    "village",
)

_REATTEMPT_TERMS = (
    "reschedule",
    "re-attempt",
    "reattempt",
    "redeliver",
    "deliver again",
    "try again",
    "send again",
    "delivery again",
    "dobara",
    "dubara",
    "phir se",
    "फिर से",
    "दोबारा",
    "மீண்டும்",
    "மறுபடியும்",
)

_THANKS_TERMS = {
    "thanks",
    "thank you",
    "thank you so much",
    "thanks a lot",
    "bye",
    "goodbye",
    "dhanyavaad",
    "shukriya",
    "धन्यवाद",
    "शुक्रिया",
    "நன்றி",
}


# Fixed closing replies.
# These are separate from operational success messages.

_CLOSE_MESSAGES = {
    "english": "Thank you for contacting us. Have a good day!",
    "hinglish": "Dhanyavaad! Aapka din shubh rahe.",
    "hindi": "हमसे संपर्क करने के लिए धन्यवाद। आपका दिन शुभ हो!",
    "tamil": "எங்களைத் தொடர்பு கொண்டதற்கு நன்றி. உங்கள் நாள் இனிதாக அமையட்டும்!",
}

_DETAIL_PROMPTS = {
    "sunday": {
        "english": "Deliveries are not available on Sundays. Please share another day within the next 3 days (Monday to Saturday).",
        "hinglish": "Sunday ko delivery nahi hoti hai. Please aaj se 3 din ke andar koi aur din batayein (Monday se Saturday).",
        "hindi": "रविवार को डिलीवरी उपलब्ध नहीं है। कृपया अगले 3 दिनों के भीतर (सोमवार से शनिवार) कोई अन्य दिन बताएं।",
        "tamil": "ஞாயிற்றுக்கிழமை டெலிவரி இல்லை. அடுத்த 3 நாட்களுக்குள் (திங்கள் முதல் சனி வரை) வேறு ஒரு நாளைக் கூறவும்.",
    },
    "out_of_range": {
        "english": "I can only schedule a re-attempt within the next 3 days (excluding Sunday). Please share an earlier date.",
        "hinglish": "Re-attempt sirf aaj se 3 din ke andar (Sunday chhodkar) schedule ho sakta hai. Please koi pehle ka din batayein.",
        "hindi": "री-अटेम्प्ट केवल अगले 3 दिनों के भीतर (रविवार छोड़कर) शेड्यूल हो सकता है। कृपया पहले का कोई दिन बताएं।",
        "tamil": "அடுத்த 3 நாட்களுக்குள் (ஞாயிறு தவிர) மட்டுமே மறு முயற்சியை பதிவு செய்ய முடியும். தயவுசெய்து அதற்குள் ஒரு நாளைக் கூறவும்.",
    },
    "ask_date": {
        "english": "Which delivery day within the next 3 days (excluding Sunday) works best for you?",
        "hinglish": "Aaj se 3 din ke andar (Sunday chhodkar) kaunsa din aapke liye theek rahega?",
        "hindi": "अगले 3 दिनों के भीतर (रविवार छोड़कर) कौन सा दिन आपके लिए ठीक रहेगा?",
        "tamil": "அடுத்த 3 நாட்களுக்குள் (ஞாயிறு தவிர) எந்த நாள் உங்களுக்கு வசதியாக இருக்கும்?",
    },
    "ask_slot": {
        "english": "Which time slot works best for you: morning, afternoon, or evening?",
        "hinglish": "Please batayein kaunsa time slot theek rahega: morning (subah), afternoon (dopahar), ya evening (shaam)?",
        "hindi": "कृपया बताएं कौन सा समय स्लॉट ठीक रहेगा: सुबह, दोपहर या शाम?",
        "tamil": "எந்த நேர ஸ்லாட் உங்களுக்கு வசதியாக இருக்கும்: காலை, மதியம் அல்லது மாலை?",
    },
    "ask_pincode": {
        "english": "I still need a valid 6-digit pincode to update your address. Please send just the 6-digit pincode.",
        "hinglish": "Address update karne ke liye 6-digit pincode chahiye. Please sirf apna 6-digit pincode bhej dein.",
        "hindi": "पता अपडेट करने के लिए 6 अंकों का पिनकोड आवश्यक है। कृपया केवल अपना 6 अंकों का पिनकोड भेजें।",
        "tamil": "முகவரியை மாற்ற 6 இலக்க பின்கோடு தேவை. தயவுசெய்து 6 இலக்க பின்கோடை மட்டும் அனுப்பவும்.",
    },
    "ask_address": {
        "english": "I still need your complete delivery address. Please share your house/flat number, landmark, and 6-digit pincode.",
        "hinglish": "Address update karne ke liye poora pata chahiye. Please house/flat number, landmark aur 6-digit pincode bhej dein.",
        "hindi": "पता अपडेट करने के लिए पूरा पता चाहिए। कृपया मकान/फ्लैट नंबर, लैंडमार्क और 6 अंकों का पिनकोड भेजें।",
        "tamil": "முகவரியை மாற்ற முழு முகவரி தேவை. வீட்டு/பிளாட் எண், அடையாள இடம் மற்றும் 6 இலக்க பின்கோடை அனுப்பவும்.",
    },
}

# ============================================================
# 4. STANDARD RESULT
# ============================================================

def _result(
    reply,
    state,
    tms_action=None,
    reason="",
):
    return {
        "reply": reply,
        "state": state,
        "tms_action": tms_action,
        "reason": reason,
    }


def _clear_proposal(state: dict) -> None:
    state["proposed_action"] = None


def _clear_draft(state: dict) -> None:
    state["draft"] = {}


def _supported_reply_language(
    state: dict,
    resolved_language: str,
) -> str | None:
    """Never choose an arbitrary fallback for an unsupported language."""

    if resolved_language in SUPPORTED_LANGUAGES:
        return resolved_language

    return None


def _handoff(
    state: dict,
    language: str | None,
    reason: str,
):
    state["status"] = "handed_to_staff"
    _clear_proposal(state)
    _clear_draft(state)

    reply = (
        render_template(language, "human_handoff")
        if language in SUPPORTED_LANGUAGES
        else None
    )

    return _result(
        reply,
        state,
        reason=reason,
    )


# ============================================================
# 5. CONFIRMATION PROMPTS
# ============================================================

def _format_address(
    address: dict,
    language: str,
) -> str:
    """Format an address confirmation in a language-aware manner."""

    parts = []

    line1 = address.get("line1")

    if line1:
        parts.append(line1)

    landmark = address.get("landmark")

    if landmark:

        if language == "hindi":
            parts.append(f"{landmark} के पास")

        elif language == "tamil":
            parts.append(f"{landmark} அருகில்")

        elif language == "hinglish":
            parts.append(f"{landmark} ke paas")

        else:
            parts.append(f"near {landmark}")

    if address.get("city"):
        parts.append(str(address["city"]))

    if address.get("pincode"):
        parts.append(str(address["pincode"]))

    return ", ".join(parts)


def _confirmation_reply(
    language: str,
    proposed_action: dict,
    awb: str,
) -> str:
    """Rebuild a confirmation prompt from the saved proposal."""

    action = proposed_action["action"]
    body = proposed_action["body"]

    if action == "reattempt":

        return render_template(
            language,
            "confirm_reattempt",
            date=body["date"],
            slot=body["slot"],
        )

    if action == "address":

        return render_template(
            language,
            "confirm_address",
            address=_format_address(body, language),
        )

    if action == "payment-mode":

        return render_template(
            language,
            "confirm_prepaid",
        )

    if action == "rto":

        return render_template(
            language,
            "confirm_rto",
            awb=awb,
        )

    raise ValueError(
        f"Unsupported confirmation action: {action}"
    )


def _success_reply(
    language: str,
    proposed_action: dict,
    awb: str,
) -> str:
    """Build a success response only after TMS write success."""

    action = proposed_action["action"]
    body = proposed_action["body"]

    if action == "reattempt":

        return render_template(
            language,
            "success_reattempt",
            date=body["date"],
            slot=body["slot"],
        )

    if action == "address":

        return render_template(
            language,
            "success_address",
        )

    if action == "payment-mode":

        return render_template(
            language,
            "success_prepaid",
        )

    if action == "rto":

        return render_template(
            language,
            "success_rto",
            awb=awb,
        )

    raise ValueError(
        f"Unsupported success action: {action}"
    )


# ============================================================
# 6. ADDRESS VALIDATION HELPERS
# ============================================================


def _looks_like_address_payload(address: dict) -> bool:
    """
    Determine whether the customer supplied actual address details.

    A pincode correction such as:
        Sorry, it is 400021

    must NOT be interpreted as a new address.

    Require an actual house number or meaningful address
    component before treating a message as a replacement address.
    """

    line1 = address.get("line1")

    if not isinstance(line1, str) or not line1.strip():
        return False

    normalized = _norm(line1)

    if not normalized:
        return False

    request_only = {
        "address",
        "wrong",
        "missing",
        "galat",
        "पता",
        "गलत",
        "முகவரி",
    }

    if normalized in request_only:
        return False

    # A house number or numeric address component is strong evidence.
    if re.search(r"\d", line1):
        return True

    # Explicit address components are also strong evidence.
    if _matches_any(
        normalized,
        _ADDRESS_DETAIL_TERMS,
    ):
        return True

    # A comma or multiple conversational words alone
    # are NOT sufficient evidence of an address.

    return False



def _address_request_without_payload(
    text: str,
    address: dict,
) -> bool:
    """Check whether the customer requests an address change
    without supplying a recognizable new address.
    """

    request = _matches_any(
        _norm(text),
        _ADDRESS_REQUEST_TERMS,
    )

    has_payload = _looks_like_address_payload(address)

    return request and not has_payload


def _save_address_draft(
    state: dict,
    address: dict,
) -> None:
    """Preserve collected address details while awaiting pincode."""

    state["draft"] = {
        "line1": address.get("line1") or "",
        "landmark": address.get("landmark") or "",
        "city": (
            address.get("city")
            or state.get("current_city")
            or ""
        ),
        "awaiting_pincode": True,
    }

    state["status"] = "waiting_for_details"


def _check_address_pincode(
    tms_client,
    pincode: str,
) -> dict:
    """Check serviceability using the parser's safe TMS wrapper."""

    if tms_client is None:

        return {
            "valid": False,
            "serviceable": False,
            "error": "verification_unavailable",
        }

    try:

        result = check_pincode_serviceable(
            tms_client,
            pincode,
        )

    except Exception:

        return {
            "valid": False,
            "serviceable": False,
            "error": "verification_unavailable",
        }

    if not isinstance(result, dict):
        return {
            "valid": False,
            "serviceable": False,
            "error": "unexpected_response",
        }

    if (
        "valid" not in result
        or "serviceable" not in result
    ):
        return {
            "valid": False,
            "serviceable": False,
            "error": "unexpected_response",
        }

    return result


# ============================================================
# 7. INITIAL CONVERSATION
# ============================================================

def start_conversation(shipment: dict) -> dict:
    """
    Create initial conversation state.

    Unsupported stored preferences are handed to staff.
    No unsupported customer is automatically greeted in English.
    """

    shipment = shipment if isinstance(shipment, dict) else {}

    brand = shipment.get("brand") or "Dellivery"
    awb = shipment.get("awb") or ""

    customer = shipment.get("customer") or {}
    current_address = shipment.get("address") or {}

    preferred_language = (
        shipment.get("preferred_language")
        or customer.get("preferred_language")
    )

    language, source = resolve_language(
        text=None,
        preferred_language=preferred_language,
        previous_language=None,
    )

    state = {
        "awb": awb,
        "brand": brand,
        "reason_code": shipment.get(
            "reason_code",
            "CUSTOMER_NOT_REACHABLE",
        ),
        "preferred_language": preferred_language,
        "language": (
            language
            if language in SUPPORTED_LANGUAGES
            else None
        ),
        "language_source": source,
        "status": (
            "handed_to_staff"
            if language == "unsupported"
            else "waiting_for_reply"
        ),
        "proposed_action": None,
        "draft": {},
        "clarify_count": 0,
        "current_city": current_address.get("city", ""),
    }

    if language == "unsupported":

        return _result(
            None,
            state,
            reason="unsupported preferred language; staff assistance required",
        )

    reply = render_template(
        language,
        "opening",
        brand=brand,
        awb=awb,
    )

    return _result(
        reply,
        state,
        reason=f"opening sent in {language}",
    )


# ============================================================
# 8. TMS WRITE COMPLETION
# ============================================================

def complete_tms_write(
    state: dict,
    success: bool,
    retryable: bool = True,
) -> dict:
    """
    Called by the backend after attempting a TMS write.

    Confirmation flow:
        handle_message()
            -> write_pending
            -> backend TMSClient.write()
            -> complete_tms_write()

    Success:
        status = resolved
        clear proposal
        return success template

    Retryable failure:
        retain write_pending
        return the same action and body for retry

    Permanent failure:
        hand over to staff

    The backend MUST reuse the original idempotency key
    when retrying the returned action.

    This function does not call the TMS itself.
    """

    if not isinstance(state, dict):
        raise ValueError("Conversation state must be a dictionary")

    updated = deepcopy(state)

    if updated.get("status") != "write_pending":
        raise ValueError(
            "Conversation is not awaiting a TMS write"
        )

    proposed = updated.get("proposed_action")

    if not isinstance(proposed, dict):
        raise ValueError(
            "Missing proposed action for pending TMS write"
        )

    language = normalize_language(
        updated.get("language")
    )

    if language is None:
        raise ValueError(
            "Cannot complete a write without a supported reply language"
        )

    if success:

        reply = _success_reply(
            language,
            proposed,
            updated.get("awb", ""),
        )

        updated["status"] = "resolved"

        _clear_proposal(updated)
        _clear_draft(updated)

        return _result(
            reply,
            updated,
            reason=f"TMS write succeeded: {proposed['action']}",
        )

    if retryable:

        updated["status"] = "write_pending"

        return _result(
            None,
            updated,
            tms_action=deepcopy(proposed),
            reason="TMS write not confirmed; retry using the same idempotency key",
        )

    updated["status"] = "handed_to_staff"

    return _result(
        render_template(language, "human_handoff"),
        updated,
        reason="TMS write failed permanently; staff assistance required",
    )


# ============================================================
# 9. MAIN MESSAGE HANDLER
# ============================================================

def handle_message(
    state: dict,
    text: str,
    tms_client=None,
    today: date | None = None,
) -> dict:
    """
    Process one customer message.

    Returns:
        {
            "reply": str | None,
            "state": dict,
            "tms_action": dict | None,
            "reason": str,
        }

    No shipment write is returned before customer confirmation.

    Opt-out is an exception because the customer's explicit
    stop instruction is itself authorization to opt out.
    """

    if not isinstance(state, dict):
        raise ValueError("Conversation state must be a dictionary")

    # Copy nested state so callers cannot be mutated accidentally.
    updated = deepcopy(state)

    updated.setdefault("draft", {})
    updated.setdefault("proposed_action", None)
    updated.setdefault("clarify_count", 0)

    awb = updated.get("awb", "")
    brand = updated.get("brand", "Dellivery")

    # --------------------------------------------------------
    # 1. TERMINAL AND PENDING-WRITE GUARD
    # --------------------------------------------------------

    if updated.get("status") in IGNORED_STATES:

        return _result(
            None,
            updated,
            reason=f"message ignored in state={updated.get('status')}",
        )

    # --------------------------------------------------------
    # 2. INPUT VALIDATION
    # --------------------------------------------------------

    if not isinstance(text, str):

        language = normalize_language(
            updated.get("language")
        )

        if language is None:

            return _handoff(
                updated,
                None,
                "invalid message input; staff assistance required",
            )

        return _result(
            render_template(language, "clarification"),
            updated,
            reason="invalid message type",
        )

    # --------------------------------------------------------
    # 3. SAFETY RULES ALWAYS RUN FIRST
    # --------------------------------------------------------

    safety = classify_safety(text)

    # Language resolution comes after the safety classification.
    # It determines whether an appropriate fixed reply exists.

    language, language_source = resolve_language(
        text=text,
        preferred_language=updated.get("preferred_language"),
        previous_language=updated.get("language"),
    )

    updated["language_source"] = language_source

    reply_language = (
        language
        if language in SUPPORTED_LANGUAGES
        else None
    )

    # --------------------------------------------------------
    # 4. OPT-OUT
    # --------------------------------------------------------

    if safety == "opt_out":

        updated["status"] = "opted_out"

        _clear_proposal(updated)
        _clear_draft(updated)

        reply = (
            render_template(reply_language, "opt_out")
            if reply_language is not None
            else None
        )

        # This is an explicitly requested opt-out,
        # so it does not require a second confirmation.

        return _result(
            reply,
            updated,
            tms_action={
                "action": "opt-out",
                "body": {},
            },
            reason="explicit customer opt-out; further messaging stopped",
        )

    # --------------------------------------------------------
    # 5. UNSUPPORTED LANGUAGE HANDOFF
    # --------------------------------------------------------

    if language == "unsupported":

        return _handoff(
            updated,
            None,
            f"unsupported or ambiguous language: {language_source}",
        )

    updated["language"] = language

    # --------------------------------------------------------
    # 6. ABUSE HANDLING
    # --------------------------------------------------------

    if safety == "abuse":

        updated["status"] = "closed"

        _clear_proposal(updated)
        _clear_draft(updated)

        return _result(
            render_template(language, "abuse_close"),
            updated,
            reason="abusive message; closed politely without shipment changes",
        )

    # --------------------------------------------------------
    # 7. NO-PROMISE HANDLING
    # --------------------------------------------------------

    if safety == "no_promise":

        # Clear any old confirmation to prevent a later
        # unrelated YES from authorizing a previous action.

        _clear_proposal(updated)

        updated["status"] = "waiting_for_reply"
        updated["clarify_count"] = 0

        return _result(
            render_template(language, "no_promise"),
            updated,
            reason="discount/refund or instruction request blocked",
        )

    # --------------------------------------------------------
    # 8. OFF-TOPIC HANDLING
    # --------------------------------------------------------

    if safety == "off_topic":

        _clear_proposal(updated)

        updated["status"] = "waiting_for_reply"
        updated["clarify_count"] = 0

        return _result(
            render_template(
                language,
                "off_topic",
                awb=awb,
            ),
            updated,
            reason="off-topic request redirected to delivery assistance",
        )

    # --------------------------------------------------------
    # 9. EMPTY MESSAGE
    # --------------------------------------------------------

    if not text.strip():

        return _result(
            render_template(language, "clarification"),
            updated,
            reason="empty message; requested clarification",
        )

    norm = _norm(text)

    # --------------------------------------------------------
    # 10. EXISTING ACTION CONFIRMATION
    # --------------------------------------------------------

    proposed = updated.get("proposed_action")

    if (
        updated.get("status") == "waiting_for_confirmation"
        and isinstance(proposed, dict)
    ):

        if is_yes(text):

            # Do not mark resolved here.
            # The TMS must confirm the actual write first.

            updated["status"] = "write_pending"

            return _result(
                None,
                updated,
                tms_action=deepcopy(proposed),
                reason=f"customer explicitly confirmed {proposed['action']}; awaiting TMS write",
            )

        if is_no(text):

            _clear_proposal(updated)
            _clear_draft(updated)

            updated["status"] = "waiting_for_reply"
            updated["clarify_count"] = 0

            return _result(
                render_template(language, "clarification"),
                updated,
                reason="customer declined proposed action; proposal cleared",
            )

        # Neither YES nor NO.
        # Never fall through to intent parsing while a
        # confirmation is pending.

        return _result(
            _confirmation_reply(
                language,
                proposed,
                awb,
            ),
            updated,
            reason="confirmation unclear; requested explicit confirmation again",
        )

    # --------------------------------------------------------
    # 11. POLITE CLOSURE
    # --------------------------------------------------------

    if (
        norm in {
            _norm(term)
            for term in _THANKS_TERMS
        }
        and not updated.get("draft")
        and not updated.get("proposed_action")
    ):

        updated["status"] = "closed"

        return _result(
            _CLOSE_MESSAGES[language],
            updated,
            reason="customer ended the conversation politely",
        )

    # --------------------------------------------------------
    # 12. ADDRESS DRAFT CONTINUATION
    # --------------------------------------------------------

    draft = updated.get("draft") or {}

    parsed_address = parse_address(text)

    # If waiting for a pincode, accept either:
    #   - a pincode alone, preserving the address draft
    #   - a complete replacement address

    if draft.get("awaiting_pincode"):

        new_address_payload = _looks_like_address_payload(
            parsed_address,
        )

        if new_address_payload:

            draft_address = {
                "line1": parsed_address.get("line1") or "",
                "landmark": parsed_address.get("landmark") or "",
                "city": updated.get("current_city", ""),
            }

            valid_pin = parsed_address.get("pincode")
            invalid_pin = parsed_address.get("invalid_pincode")

        else:

            valid_pin, invalid_pin = parse_pincode(text)

            draft_address = {
                "line1": draft.get("line1") or "",
                "landmark": draft.get("landmark") or "",
                "city": draft.get("city") or updated.get("current_city", ""),
            }

        if invalid_pin:

            _save_address_draft(
                updated,
                draft_address,
            )

            return _result(
                render_template(language, "invalid_pincode"),
                updated,
                reason="invalid pincode candidate; preserved address draft",
            )

        if valid_pin:

            serviceability = _check_address_pincode(
                tms_client,
                valid_pin,
            )

            if serviceability["error"] == "verification_unavailable":

                return _handoff(
                    updated,
                    language,
                    "pincode serviceability could not be verified",
                )

            if not serviceability["valid"]:

                _save_address_draft(
                    updated,
                    draft_address,
                )

                return _result(
                    render_template(language, "invalid_pincode"),
                    updated,
                    reason="pincode validation failed; preserved address draft",
                )

            if not serviceability["serviceable"]:

                draft_address["awaiting_pincode"] = True

                _save_address_draft(
                    updated,
                    draft_address,
                )

                return _result(
                    render_template(
                        language,
                        "unserviceable",
                        pincode=valid_pin,
                    ),
                    updated,
                    reason="pincode is not serviceable; preserved address draft",
                )

            if not draft_address.get("line1"):

                _clear_draft(updated)
                updated["status"] = "waiting_for_details"

                return _result(
                    render_template(language, "ask_address"),
                    updated,
                    reason="pincode received but full address is missing",
                )

            body = {
                "line1": draft_address["line1"],
                "landmark": draft_address["landmark"],
                "city": draft_address["city"],
                "pincode": valid_pin,
            }

            updated["proposed_action"] = {
                "action": "address",
                "body": body,
            }

            _clear_draft(updated)

            updated["status"] = "waiting_for_confirmation"

            return _result(
                _confirmation_reply(
                    language,
                    updated["proposed_action"],
                    awb,
                ),
                updated,
                reason="replacement pincode validated; awaiting address confirmation",
            )

    # --------------------------------------------------------
    # 13. PREPAID INTENT
    # --------------------------------------------------------

    if _matches_any(norm, _PREPAID_TERMS):

        updated["proposed_action"] = {
            "action": "payment-mode",
            "body": {
                "mode": "prepaid",
            },
        }

        updated["status"] = "waiting_for_confirmation"
        _clear_draft(updated)

        return _result(
            render_template(language, "confirm_prepaid"),
            updated,
            reason="prepaid intent detected; awaiting customer confirmation",
        )

    # --------------------------------------------------------
    # 14. RTO / CANCEL INTENT
    # --------------------------------------------------------

    if _matches_any(norm, _RTO_TERMS):

        updated["proposed_action"] = {
            "action": "rto",
            "body": {
                "reason": "customer_requested",
            },
        }

        updated["status"] = "waiting_for_confirmation"
        _clear_draft(updated)

        return _result(
            render_template(
                language,
                "confirm_rto",
                awb=awb,
            ),
            updated,
            reason="RTO/cancellation intent detected; awaiting confirmation",
        )

    # --------------------------------------------------------
    # 15. ADDRESS UPDATE INTENT
    # --------------------------------------------------------

    address = parsed_address

    has_address_cue = _matches_any(
        norm,
        _ADDRESS_CUE_TERMS,
    )

    has_address_payload = _looks_like_address_payload(
        address,
        
    )

    address_request = _address_request_without_payload(
        text,
        address,
    )

    address_intent = (
        (has_address_cue and has_address_payload)
        or (
            address.get("pincode")
            and has_address_payload
        )
        or address_request
    )

    if address_intent:

        # Complaint without a supplied address:
        # ask for a full address, rather than treating
        # "My address is wrong" as the new address.

        if address_request and not has_address_payload:

            _clear_draft(updated)

            updated["status"] = "waiting_for_details"

            return _result(
                render_template(language, "ask_address"),
                updated,
                reason="address change requested; complete new address required",
            )

        # Invalid pincode: keep everything else.
        if address.get("invalid_pincode"):

            _save_address_draft(
                updated,
                address,
            )

            return _result(
                render_template(language, "invalid_pincode"),
                updated,
                reason="invalid address pincode; preserved address details",
            )

        # No pincode: preserve the address and request it.
        if not address.get("pincode"):

            _save_address_draft(
                updated,
                address,
            )

            return _result(
                render_template(language, "ask_pincode"),
                updated,
                reason="address received without pincode",
            )

        # Verify a full address before proposing an action.
        if not has_address_payload:

            updated["status"] = "waiting_for_details"

            return _result(
                render_template(language, "ask_address"),
                updated,
                reason="complete address details are required",
            )

        serviceability = _check_address_pincode(
            tms_client,
            address["pincode"],
        )

        if serviceability["error"] == "verification_unavailable":

            return _handoff(
                updated,
                language,
                "pincode serviceability could not be verified",
            )

        if not serviceability["valid"]:

            _save_address_draft(
                updated,
                address,
            )

            return _result(
                render_template(language, "invalid_pincode"),
                updated,
                reason="pincode validation failed",
            )

        if not serviceability["serviceable"]:

            _save_address_draft(
                updated,
                address,
            )

            return _result(
                render_template(
                    language,
                    "unserviceable",
                    pincode=address["pincode"],
                ),
                updated,
                reason="address pincode is not serviceable",
            )

        body = {
            "line1": address["line1"],
            "landmark": address.get("landmark") or "",
            "city": updated.get("current_city", ""),
            "pincode": address["pincode"],
        }

        updated["proposed_action"] = {
            "action": "address",
            "body": body,
        }

        _clear_draft(updated)

        updated["status"] = "waiting_for_confirmation"

        return _result(
            _confirmation_reply(
                language,
                updated["proposed_action"],
                awb,
            ),
            updated,
            reason="complete address validated; awaiting customer confirmation",
        )

    # --------------------------------------------------------
    # 16. REATTEMPT DATE AND SLOT
    # --------------------------------------------------------

    parsed = parse_reattempt(
        text,
        today=today,
    )

    error = parsed.get("error")
    if error in ("sunday", "out_of_range"):
        previous_draft = dict(updated.get("draft") or {})
        previous_draft["awaiting"] = "date"
        updated["draft"] = previous_draft
        updated["status"] = "waiting_for_details"

        return _result(
            _DETAIL_PROMPTS[error][language],
            updated,
            reason=f"invalid reattempt date: {error}",
        )

    # Explicit request to reschedule without a date or slot.
    reattempt_requested = _matches_any(
        norm,
        _REATTEMPT_TERMS,
    )

    if (
        parsed.get("date") is not None
        or parsed.get("slot") is not None
        or reattempt_requested
    ):

        previous_draft = updated.get("draft") or {}

        draft_date = (
            parsed.get("date")
            or previous_draft.get("date")
        )

        draft_slot = (
            parsed.get("slot")
            or previous_draft.get("slot")
        )

        # Both date and slot collected.
        if draft_date and draft_slot:

            body = {
                "date": draft_date,
                "slot": draft_slot,
                "note": "customer confirmation received via chat",
            }

            updated["proposed_action"] = {
                "action": "reattempt",
                "body": body,
            }

            _clear_draft(updated)

            updated["status"] = "waiting_for_confirmation"

            return _result(
                _confirmation_reply(
                    language,
                    updated["proposed_action"],
                    awb,
                ),
                updated,
                reason="reattempt date and slot collected; awaiting confirmation",
            )

        # Store what was provided.
        updated["draft"] = {
            "date": draft_date,
            "slot": draft_slot,
            "awaiting": "date" if not draft_date else "slot",
        }
        updated["status"] = "waiting_for_details"

        if not draft_date:
            return _result(
                _DETAIL_PROMPTS["ask_date"][language],
                updated,
                reason="reattempt time slot missing date",
            )

        return _result(
            _DETAIL_PROMPTS["ask_slot"][language],
            updated,
            reason="reattempt date received; time slot required",
        )

    # --------------------------------------------------------
    # 17. UNCLEAR MESSAGE COUNTER
    # --------------------------------------------------------

    updated["clarify_count"] = (
        updated.get("clarify_count", 0) + 1
    )

    if updated["clarify_count"] >= 2:

        return _handoff(
            updated,
            language,
            "unclear customer intent after two clarification attempts",
        )

    draft = updated.get("draft") or {}

    if updated.get("status") == "waiting_for_details":
        if draft.get("awaiting_pincode"):
            prompt = _DETAIL_PROMPTS["ask_pincode"][language]
            reason = "unclear reply while awaiting pincode; repeated single question"
        elif draft.get("awaiting") == "date":
            prompt = _DETAIL_PROMPTS["ask_date"][language]
            reason = "unclear reply while awaiting date; repeated single question"
        elif draft.get("awaiting") == "slot":
            prompt = _DETAIL_PROMPTS["ask_slot"][language]
            reason = "unclear reply while awaiting time slot; repeated single question"
        else:
            prompt = _DETAIL_PROMPTS["ask_address"][language]
            reason = "unclear reply while awaiting address; repeated single question"

        return _result(prompt, updated, reason=reason)

    updated["status"] = "waiting_for_reply"

    return _result(
        render_template(language, "clarification"),
        updated,
        reason="unclear intent; requested clarification",
    )
