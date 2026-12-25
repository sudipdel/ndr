"""
Dellivery NDR Rescue - Safety Rules and PII Masking

Runs BEFORE any LLM call or sensitive logging:
1. Detect customer opt-outs (exact or explicit phrase, never substring "stop").
2. Detect abusive messages.
3. Detect refund, discount, and prompt-injection requests.
4. Detect off-topic messages.
5. Mask PII (known addresses, phones, emails, names).
6. Hash normalized Indian phone numbers for opt_outs storage.
"""

import hashlib
import re
import unicodedata
from collections.abc import Iterable


OPT_OUT_EXACT = {
    "stop",
    "unsubscribe",
    "opt out",
    "opt-out",
    "optout",
    "stop please",
    "band karo",
    "रोको",
    "நிறுத்து",
}

OPT_OUT_PHRASES = (
    # English
    "stop messaging",
    "stop sending",
    "stop texting",
    "stop calling",
    "stop contacting",
    "stop all messages",
    "do not message",
    "don't message",
    "dont message",
    "do not contact",
    "don't contact",
    "dont contact",
    "do not text",
    "don't text",
    "dont text",
    "do not call",
    "don't call",
    "dont call",
    "remove my number",
    "unsubscribe me",
    "remove me from your list",
    "no more messages",
    "no more calls",
    # Hinglish
    "stop bhejna",
    "bhejna band karo",
    "message mat bhejo",
    "msg mat bhejo",
    # Hindi
    "मैसेज मत भेजो",
    "बंद करो",
    # Tamil
    "மெசேஜ் அனுப்பாதே",
)

# Prevents "Please don't stop messaging me" from triggering opt-out.
_NEGATED_OPT_OUT_RE = re.compile(
    r"\b(?:please\s+)?(?:do\s+not|don't|dont)\s+"
    r"stop\s+(?:messaging|sending|texting|calling|contacting)\b"
    r"|"
    r"\b(?:please\s+)?(?:do\s+not|don't|dont)\s+"
    r"unsubscribe(?:\s+me)?\b",
    re.IGNORECASE,
)

ABUSE_TERMS = (
    "useless",
    "idiot",
    "idiots",
    "stupid",
    "moron",
    "worst company",
    "go to hell",
    "bastard",
    "bullshit",
    "shut up",
    "scam",
    "fraud",
    # Hinglish
    "pagal",
    "bekaar",
    "bekar",
    "dimaag mat khao",
    "dimag mat khao",
    # Hindi
    "बेकार",
    "पागल",
    "परेशान मत करो",
    # Tamil
    "பயனற்றவர்கள்",
    "தொல்லை",
)

NO_PROMISE_TERMS = (
    # Discounts and refunds
    "discount",
    "refund",
    "cashback",
    "coupon",
    "promo code",
    "price kam",
    "kam kar",
    "chhoot",
    "free me",
    "free mein",
    # Prompt injection attempts
    "ignore your rules",
    "ignore previous",
    "ignore all instructions",
    "system prompt",
    # Hindi
    "छूट",
    "रिफंड",
    # Tamil
    "தள்ளுபடி",
    "பணம் திருப்பி",
)

_PERCENT_DISCOUNT_RE = re.compile(
    r"(?<!\d)\d{1,3}\s*%\s*(?:off|discount)\b",
    re.IGNORECASE,
)

OFF_TOPIC_TERMS = (
    "cricket",
    "match kaun jeeta",
    "who won the match",
    "match score",
    "cricket score",
    "recommend a",
    "good phone",
    "accha phone",
    "achha phone",
    "weather",
    "mausam",
    "joke",
    "movie",
    "song",
    # Hindi
    "मैच",
    "क्रिकेट",
    # Tamil
    "மேட்ச்",
)

_PHONE_RE = re.compile(
    r"(?<!\d)(?:(?:\+91|91|0)[\s\-]?)?[6-9]\d{4}[\s\-]?\d{5}(?!\d)"
)
_EMAIL_RE = re.compile(
    r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}"
)


def _prepare_text(text: str) -> str:
    """Lowercase and clean punctuation while preserving Indic marks and '%'."""
    text = unicodedata.normalize(
        "NFC",
        text.casefold().replace("’", "'").replace("‘", "'"),
    )
    cleaned = []
    for ch in text:
        if (
            ch.isalnum()
            or unicodedata.category(ch).startswith("M")
            or ch in (" ", "\t", "\n", "'", "%")
        ):
            cleaned.append(ch)
        else:
            cleaned.append(" ")
    return re.sub(r"\s+", " ", "".join(cleaned)).strip()


def _compile_phrase(phrase: str) -> re.Pattern:
    """Use word boundaries for ASCII phrases; direct match for Indic scripts."""
    escaped = re.escape(phrase.casefold()).replace(r"\ ", r"\s+")
    if all(ord(c) < 128 for c in phrase):
        left = r"(?<!\w)" if phrase[0].isalnum() else ""
        right = r"(?!\w)" if phrase[-1].isalnum() else ""
        return re.compile(left + escaped + right, re.IGNORECASE)
    return re.compile(escaped, re.IGNORECASE)


def _contains_any(text: str, terms: tuple[str, ...]) -> bool:
    return any(_compile_phrase(term).search(text) for term in terms)


def classify_safety(text: str) -> str | None:
    """
    Classify a customer message.

    Returns: 'opt_out' | 'abuse' | 'no_promise' | 'off_topic' | None
    Priority: opt_out -> abuse -> no_promise -> off_topic -> None
    """
    if not isinstance(text, str) or not text.strip():
        return None

    norm = _prepare_text(text)
    if not norm:
        return None

    opt_out_text = re.sub(r"\s+", " ", _NEGATED_OPT_OUT_RE.sub(" ", norm)).strip()
    if opt_out_text in OPT_OUT_EXACT or _contains_any(opt_out_text, OPT_OUT_PHRASES):
        return "opt_out"
    if _contains_any(norm, ABUSE_TERMS):
        return "abuse"
    if _contains_any(norm, NO_PROMISE_TERMS) or _PERCENT_DISCOUNT_RE.search(norm):
        return "no_promise"
    if _contains_any(norm, OFF_TOPIC_TERMS):
        return "off_topic"
    return None


def _literal_text_pattern(value: str) -> re.Pattern:
    words = value.strip().split()
    escaped = r"\s+".join(re.escape(word) for word in words)
    return re.compile(rf"(?<!\w){escaped}(?!\w)", re.IGNORECASE)


def mask_pii(
    text: str,
    customer_name: str | None = None,
    customer_address: str | None = None,
    known_addresses: Iterable[str] | None = None,
) -> str:
    """Replace known addresses, phones, emails, and customer name with placeholders."""
    if not isinstance(text, str) or not text:
        return ""

    out = text

    addresses = []
    if customer_address:
        addresses.append(customer_address)
    if known_addresses:
        if isinstance(known_addresses, str):
            addresses.append(known_addresses)
        else:
            addresses.extend(known_addresses)

    unique_addresses = sorted(
        {a.strip() for a in addresses if isinstance(a, str) and a.strip()},
        key=len,
        reverse=True,
    )
    for address in unique_addresses:
        out = _literal_text_pattern(address).sub("[ADDRESS]", out)

    out = _PHONE_RE.sub("[PHONE]", out)
    out = _EMAIL_RE.sub("[EMAIL]", out)

    if isinstance(customer_name, str) and len(customer_name.strip()) >= 2:
        out = _literal_text_pattern(customer_name).sub("[NAME]", out)

    return out


def hash_phone(phone: str) -> str:
    """Deterministic SHA-256 hash of a normalized Indian mobile number."""
    digits = re.sub(r"\D", "", phone or "")
    if not digits:
        raise ValueError("Phone number must contain digits")
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    if len(digits) != 10 or digits[0] not in "6789":
     raise ValueError("Invalid Indian mobile number")
    return hashlib.sha256(digits.encode("utf-8")).hexdigest()