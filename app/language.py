
"""
Dellivery NDR Rescue - Language Detection, Resolution and Templates

Fully supported:
    English
    Hinglish
    Hindi
    Tamil

Additional unsupported languages/scripts:
    Bengali/Assamese
    Banglish (Romanized Bengali)
    Telugu
    Kannada
    Malayalam
    Gujarati
    Punjabi
    Odia
    Arabic/Urdu script

This module is independent of FastAPI, PostgreSQL and TMS.

Language-resolution rules:
1. Detect unsupported scripts first.
2. Detect Banglish separately from Hinglish.
3. Detect confidently supported languages.
4. Retain the previous language for short acknowledgements.
5. Retain the established language when a substantive message
   is ambiguous.
6. Use TMS preference when no previous language exists.
7. Default to English only when there is no meaningful message
   and no preference.

Unsupported languages must be handed to a human.
They must never silently receive an English template.

Tamil templates require native-speaker review.
"""

import re
import unicodedata


# ============================================================
# 1. LANGUAGE CONFIGURATION
# ============================================================

SUPPORTED_LANGUAGES = {
    "english",
    "hinglish",
    "hindi",
    "tamil",
}


LANGUAGE_MAP = {
    # English
    "en": "english",
    "eng": "english",
    "english": "english",

    # Hindi
    "hi": "hindi",
    "hin": "hindi",
    "hindi": "hindi",

    # Tamil
    "ta": "tamil",
    "tam": "tamil",
    "tamil": "tamil",

    # Hinglish
    "hinglish": "hinglish",
    "hi-en": "hinglish",
    "hi-latn": "hinglish",
}


UNSUPPORTED_LANGUAGE_CODES = {
    # Telugu
    "te": "telugu",
    "tel": "telugu",
    "telugu": "telugu",

    # Kannada
    "kn": "kannada",
    "kan": "kannada",
    "kannada": "kannada",

    # Bengali and Assamese share a script.
    "bn": "bengali_assamese",
    "ben": "bengali_assamese",
    "bengali": "bengali_assamese",
    "as": "bengali_assamese",
    "assamese": "bengali_assamese",

    # Malayalam
    "ml": "malayalam",
    "mal": "malayalam",
    "malayalam": "malayalam",

    # Gujarati
    "gu": "gujarati",
    "guj": "gujarati",
    "gujarati": "gujarati",

    # Punjabi
    "pa": "punjabi",
    "pan": "punjabi",
    "punjabi": "punjabi",

    # Odia
    "or": "odia",
    "ori": "odia",
    "odia": "odia",

    # Arabic/Urdu script
    "ur": "arabic_script",
    "arabic_script": "arabic_script",
}


# ============================================================
# 2. UNICODE SCRIPT DETECTION
# ============================================================

# These ranges identify writing systems, not always exact
# spoken languages. Bengali and Assamese, for example,
# share a writing system.

SCRIPT_RANGES = {
    "hindi": (0x0900, 0x097F),
    "bengali_assamese": (0x0980, 0x09FF),
    "punjabi": (0x0A00, 0x0A7F),
    "gujarati": (0x0A80, 0x0AFF),
    "odia": (0x0B00, 0x0B7F),
    "tamil": (0x0B80, 0x0BFF),
    "telugu": (0x0C00, 0x0C7F),
    "kannada": (0x0C80, 0x0CFF),
    "malayalam": (0x0D00, 0x0D7F),
    "arabic_script": (0x0600, 0x06FF),
}

SUPPORTED_SCRIPTS = {
    "hindi",
    "tamil",
}


def _script_counts(text: str) -> dict[str, int]:
    """
    Count Unicode letters and combining marks by script.

    Punctuation, whitespace and digits are not considered
    language evidence.
    """

    counts = {}

    for char in text:

        category = unicodedata.category(char)

        if not (
            category.startswith("L")
            or category.startswith("M")
        ):
            continue

        code = ord(char)

        for script, (start, end) in SCRIPT_RANGES.items():

            if start <= code <= end:

                counts[script] = (
                    counts.get(script, 0) + 1
                )

                break

    return counts


# ============================================================
# 3. LANGUAGE CODE NORMALIZATION
# ============================================================

def normalize_language(
    code: str | None,
) -> str | None:
    """
    Convert supported external language values to internal names.

    Examples:
        en -> english
        hi -> hindi
        ta -> tamil
        hinglish -> hinglish

    Unknown and unsupported values return None.
    """

    if not isinstance(code, str):
        return None

    return LANGUAGE_MAP.get(
        code.strip().casefold()
    )


def normalize_unsupported_language(
    code: str | None,
) -> str | None:
    """Normalize a known unsupported language code or name."""

    if not isinstance(code, str):
        return None

    return UNSUPPORTED_LANGUAGE_CODES.get(
        code.strip().casefold()
    )


# ============================================================
# 4. UNSUPPORTED SCRIPT DETECTION
# ============================================================

def detect_unsupported_language(
    text: str | None,
) -> str | None:
    """
    Identify unsupported writing systems.

    Examples:
        Telugu script -> telugu
        Kannada script -> kannada
        Bengali script -> bengali_assamese
        Malayalam script -> malayalam

    Returns:
        One unsupported script name,
        multiple_unsupported_scripts,
        or None.
    """

    if not isinstance(text, str) or not text.strip():
        return None

    counts = _script_counts(text)

    unsupported = [
        script
        for script, count in counts.items()
        if count > 0 and script not in SUPPORTED_SCRIPTS
    ]

    if len(unsupported) == 1:
        return unsupported[0]

    if len(unsupported) > 1:
        return "multiple_unsupported_scripts"

    return None


def _has_mixed_supported_scripts(text: str) -> bool:
    """Detect a message containing both Hindi and Tamil scripts."""

    counts = _script_counts(text)

    return (
        counts.get("hindi", 0) > 0
        and counts.get("tamil", 0) > 0
    )


# ============================================================
# 5. TEXT NORMALIZATION
# ============================================================

def _normalize_text(text: str) -> str:
    """
    Normalize customer text without breaking Indic characters.

    Preserves:
        Unicode letters
        Combining marks
        Numbers
        Apostrophes
        Whitespace
    """

    text = unicodedata.normalize(
        "NFC",
        text.casefold(),
    )

    text = (
        text.replace("’", "'")
        .replace("‘", "'")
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


def _latin_words(text: str) -> list[str]:
    """Extract lowercase Latin-script words."""

    return re.findall(
        r"[a-z]+",
        text.casefold(),
    )


def _has_latin_letters(text: str) -> bool:
    return bool(
        re.search(r"[a-zA-Z]", text)
    )


def _has_meaningful_letters(text: str) -> bool:
    return any(
        unicodedata.category(char).startswith("L")
        for char in text
    )


# ============================================================
# 6. SHORT ACKNOWLEDGEMENT DETECTION
# ============================================================

_AMBIGUOUS_SHORT = {
    # English
    "ok",
    "okay",
    "k",
    "yes",
    "no",
    "yup",
    "yep",
    "sure",
    "thanks",
    "thank you",
    "correct",
    "right",
    "done",
    "fine",
    "hmm",
    "ok thanks",
    "okay thanks",
    "yes please",
    "yes correct",

    # Hinglish
    "ji",
    "haan",
    "han",

    # Hindi
    "हाँ",
    "हां",
    "नहीं",
    "ठीक है",

    # Tamil
    "ஆம்",
    "இல்லை",
    "சரி",
    "ஆமாம்",
    "நன்றி",
}


def is_short_acknowledgement(
    text: str | None,
) -> bool:
    """
    Determine whether a message is a short acknowledgement.

    Such messages must not change the established language.
    """

    if not isinstance(text, str) or not text.strip():
        return False

    normalized = _normalize_text(text)

    return normalized in _AMBIGUOUS_SHORT


# ============================================================
# 7. ROMANIZED BENGALI (BANGLISH) DETECTION
# ============================================================

# Distinctive Bengali words written using Latin characters.
#
# Common shared words such as "kal" are deliberately excluded.
# A minimum of two different Bengali indicators is required.

_BANGLISH_WORDS = {
    "ami",
    "amar",
    "amake",
    "apni",
    "apnar",
    "apnake",
    "achen",
    "achi",
    "ache",
    "ashbo",
    "asbo",
    "ashben",
    "asben",
    "asche",
    "barite",
    "bari",
    "bhalo",
    "valo",
    "kemon",
    "keno",
    "korbo",
    "korben",
    "jacchi",
    "jachhi",
    "jabo",
    "thakbo",
    "thakben",
    "kothay",
    "ekhane",
    "okhane",
    "tomar",
    "tomake",
    "khub",
    "naaki",
    "hocche",
    "hoche",
    "hoyeche",
    "hobe",
    "chai",
    "chaiben",
    "pabo",
    "paben",
    "dorkar",
}


def detect_unsupported_latin_language(
    text: str | None,
) -> str | None:
    """
    Detect likely Bengali written using Latin characters.

    Examples:
        Ami kal ashbo.
        Apni kemon achen?
        Amar parcel kothay?

    Requires at least two distinctive indicators.

    This is a heuristic, not a universal transliteration detector.
    """

    if not isinstance(text, str) or not text.strip():
        return None

    normalized = unicodedata.normalize(
        "NFKC",
        text.casefold(),
    )

    words = set(
        _latin_words(normalized)
    )

    matches = words.intersection(
        _BANGLISH_WORDS
    )

    if len(matches) >= 2:
        return "bengali_assamese"

    return None


# ============================================================
# 8. SUPPORTED LATIN-SCRIPT VOCABULARY
# ============================================================

# Distinctive Roman Hindi indicators.
# These are stronger evidence than generic English connectors.

_HINGLISH_STRONG_WORDS = {
    "haan",
    "han",
    "nahi",
    "nahin",
    "parso",
    "parson",
    "subah",
    "dopahar",
    "shaam",
    "sham",
    "ghar",
    "theek",
    "thik",
    "sahi",
    "hai",
    "hoon",
    "hun",
    "mujhe",
    "mera",
    "meri",
    "aap",
    "aapka",
    "aapki",
    "aapko",
    "bhej",
    "bhejo",
    "bhejna",
    "band",
    "karo",
    "chahiye",
    "galat",
    "kyun",
    "kya",
    "aaj",
    "kaun",
    "jeeta",
    "bhaiya",
    "pagal",
    "bekaar",
    "bekar",
    "dimaag",
    "dimag",
    "pehle",
    "lunga",
    "accha",
    "achha",
    "maine",
    "kiya",
    "abhi",
    "paisa",
    "batao",
    "tha",
    "thi",
    "raha",
    "rahi",
    "karna",
    "kar",
    "mat",
    "phir",
    "sakta",
    "sakti",
    "wala",
    "wali",
    "dena",
    "baar",
    "chalo",
    "jao",
    "kyunki",
    "mil",
    "rahe",
    "aaunga",
    "aaungi",
    "aunga",
    "aungi",
    "rahunga",
    "rahungi",
}


# Weaker connectors.
# At least two distinct weak indicators are required.

_HINGLISH_WEAK_WORDS = {
    "main",
    "mein",
    "pe",
    "par",
    "se",
    "bhi",
    "aur",
    "toh",
    "ka",
    "ki",
    "ko",
    "ke",
    "baad",
    "tak",
    "liye",
    "kal",
}


# Common English vocabulary.
# Generic words are useful collectively, not individually.

_ENGLISH_CUES = {
    "i",
    "you",
    "your",
    "we",
    "our",
    "they",
    "the",
    "and",
    "but",
    "please",
    "delivery",
    "deliver",
    "delivered",
    "order",
    "address",
    "tomorrow",
    "today",
    "morning",
    "afternoon",
    "evening",
    "house",
    "number",
    "pincode",
    "want",
    "need",
    "have",
    "has",
    "had",
    "is",
    "are",
    "was",
    "were",
    "will",
    "would",
    "can",
    "could",
    "should",
    "not",
    "this",
    "that",
    "with",
    "from",
    "for",
    "here",
    "there",
    "send",
    "share",
    "come",
    "home",
    "help",
    "which",
    "what",
    "when",
    "where",
    "how",
    "online",
    "payment",
    "pay",
    "slot",
    "time",
    "change",
    "correct",
    "available",
    "thank",
    "sorry",
    "hello",
    "hi",
    "my",
    "me",
    "it",
    "at",
    "in",
    "on",
    "to",
    "of",
    "am",
    "be",
    "been",
    "do",
    "does",
    "did",
    "about",
    "again",
    "another",
    "now",
    "package",
    "parcel",
    "late",
    "reschedule",
    "confirm",
    "service",
    "support",
    "check",
    "please",
}


# ============================================================
# 9. SUPPORTED LANGUAGE DETECTION
# ============================================================

def detect_language(
    text: str | None,
) -> str | None:
    """
    Detect one of the four supported languages.

    Returns:
        english
        hinglish
        hindi
        tamil

    Returns None when evidence is insufficient.

    Unsupported scripts and Banglish are handled separately.
    """

    if not isinstance(text, str) or not text.strip():
        return None

    normalized = _normalize_text(text)

    if not normalized:
        return None

    # Short acknowledgements do not switch language.
    if is_short_acknowledgement(normalized):
        return None

    # Unsupported scripts are not supported languages.
    if detect_unsupported_language(normalized) is not None:
        return None

    # Banglish must be checked separately.
    if detect_unsupported_latin_language(normalized) is not None:
        return None

    counts = _script_counts(normalized)

    # Both supported Indic scripts together are ambiguous.
    if (
        counts.get("hindi", 0) > 0
        and counts.get("tamil", 0) > 0
    ):
        return None

    if counts.get("hindi", 0) > 0:
        return "hindi"

    if counts.get("tamil", 0) > 0:
        return "tamil"

    # Remaining text is Latin-script text.
    words = _latin_words(normalized)

    if not words:
        return None

    word_set = set(words)

    hinglish_strong = (
        word_set & _HINGLISH_STRONG_WORDS
    )

    hinglish_weak = (
        word_set & _HINGLISH_WEAK_WORDS
    )

    english_matches = (
        word_set & _ENGLISH_CUES
    )

    # Strong Hinglish vocabulary takes priority.
    if hinglish_strong:
        return "hinglish"

    # Two weak Hindi connectors provide additional evidence.
    # Require at least three words to reduce false positives.
    if len(words) >= 3 and len(hinglish_weak) >= 2:
        return "hinglish"

    # Require multiple English indicators.
    if len(english_matches) >= 2:
        return "english"

    # Unknown Latin text must not be guessed.
    return None


# ============================================================
# 10. LANGUAGE RESOLUTION
# ============================================================

def resolve_language(
    text: str | None = None,
    preferred_language: str | None = None,
    previous_language: str | None = None,
) -> tuple[str, str]:
    """
    Resolve the language to use for the next reply.

    Returns:
        (language, source)

    Examples:
        ("english", "detected")
        ("hindi", "previous")
        ("tamil", "preferred")
        ("unsupported", "unsupported_script:telugu")
        ("unsupported", "unsupported_latin:bengali_assamese")
        ("english", "previous_uncertain")

    Priority:
        1. Unsupported Unicode scripts.
        2. Mixed Hindi/Tamil scripts.
        3. Romanized unsupported-language detection.
        4. Confident supported-language detection.
        5. Previous language for acknowledgements.
        6. Previous language for uncertain messages.
        7. TMS preference.
        8. English default for neutral messages only.

    IMPORTANT:
        When language == "unsupported", the caller must pause
        automated replies and arrange human assistance.

        Do not call get_template("unsupported", ...).
    """

    message = text if isinstance(text, str) else ""

    # --------------------------------------------------------
    # 1. Unsupported Unicode scripts
    # --------------------------------------------------------

    unsupported = detect_unsupported_language(message)

    if unsupported is not None:
        return (
            "unsupported",
            f"unsupported_script:{unsupported}",
        )

    # --------------------------------------------------------
    # 2. Mixed supported scripts
    # --------------------------------------------------------

    if _has_mixed_supported_scripts(message):
        return (
            "unsupported",
            "mixed_supported_scripts",
        )

    # --------------------------------------------------------
    # 3. Unsupported Latin-script language: Banglish
    # --------------------------------------------------------

    unsupported_latin = detect_unsupported_latin_language(
        message
    )

    if unsupported_latin is not None:
        return (
            "unsupported",
            f"unsupported_latin:{unsupported_latin}",
        )

    # --------------------------------------------------------
    # 4. Confident message detection
    # --------------------------------------------------------

    detected = detect_language(message)

    if detected is not None:
        return detected, "detected"

    # --------------------------------------------------------
    # 5. Determine whether message is neutral
    # --------------------------------------------------------

    neutral = (
    not message.strip()
    or is_short_acknowledgement(message)
    )

    # --------------------------------------------------------
    # 6. Normalize previous conversation language
    # --------------------------------------------------------

    previous = normalize_language(previous_language)

    previous_unsupported = normalize_unsupported_language(
        previous_language
    )

    # --------------------------------------------------------
    # 7. Retain previous language
    # --------------------------------------------------------

    if previous is not None:

        return (
            previous,
            "previous" if neutral else "previous_uncertain",
        )

    if previous_unsupported is not None:

        return (
            "unsupported",
            f"previous_unsupported:{previous_unsupported}",
        )

    # --------------------------------------------------------
    # 8. Use stored TMS preference
    # --------------------------------------------------------

    preferred = normalize_language(preferred_language)

    preferred_unsupported = normalize_unsupported_language(
        preferred_language
    )

    if preferred is not None:

        return (
            preferred,
            "preferred" if neutral else "preferred_uncertain",
        )

    if preferred_unsupported is not None:

        return (
            "unsupported",
            f"preferred_unsupported:{preferred_unsupported}",
        )

    # --------------------------------------------------------
    # 9. No reliable language information
    # --------------------------------------------------------

    if neutral:
        return "english", "default"

    if _has_latin_letters(message):
        return (
            "unsupported",
            "unrecognized_latin",
        )

    return (
        "unsupported",
        "unrecognized_language",
    )


# ============================================================
# 11. LOCALIZED TIME-SLOT LABELS
# ============================================================

SLOT_LABELS = {
    "english": {
        "morning": "morning",
        "afternoon": "afternoon",
        "evening": "evening",
    },

    "hinglish": {
        "morning": "subah",
        "afternoon": "dopahar",
        "evening": "shaam",
    },

    "hindi": {
        "morning": "सुबह",
        "afternoon": "दोपहर",
        "evening": "शाम",
    },

    "tamil": {
        "morning": "காலை",
        "afternoon": "மதியம்",
        "evening": "மாலை",
    },
}


# ============================================================
# 12. REQUIRED TEMPLATE KEYS
# ============================================================

REQUIRED_TEMPLATE_KEYS = {
    "opening",
    "ask_delivery_date",
    "ask_time_slot",
    "ask_address",
    "ask_pincode",
    "invalid_pincode",
    "unserviceable",
    "confirm_reattempt",
    "confirm_address",
    "confirm_prepaid",
    "confirm_rto",
    "success_reattempt",
    "success_address",
    "success_prepaid",
    "success_rto",
    "opt_out",
    "abuse_close",
    "no_promise",
    "off_topic",
    "clarification",
    "human_handoff",
}


# ============================================================
# 13. FIXED REPLY TEMPLATES
# ============================================================

TEMPLATES = {

    # --------------------------------------------------------
    # ENGLISH
    # --------------------------------------------------------

    "english": {

        "opening":
            "Hi! We couldn't complete delivery for your {brand} order ({awb}). How would you like to proceed?",

        "ask_delivery_date":
            "Which day would you like us to re-attempt delivery (today to 3 days ahead, except Sunday)?",

        "ask_time_slot":
            "Which time slot works best: morning, afternoon, or evening?",

        "ask_address":
            "Please share your complete address (house number, landmark, and 6-digit pincode).",

        "ask_pincode":
            "Please share your 6-digit pincode so we can check serviceability.",

        "invalid_pincode":
            "That pincode doesn't look valid. Please share a valid 6-digit pincode.",

        "unserviceable":
            "Sorry, we don't currently deliver to pincode {pincode}. Could you share another serviceable address?",

        "confirm_reattempt":
            "Confirming: re-attempt on {date} in the {slot}. Is that right?",

        "confirm_address":
            "Confirming updated address: {address}. Is that right?",

        "confirm_prepaid":
            "Confirming: switch payment mode to prepaid? Is that right?",

        "confirm_rto":
            "Confirming: cancel and return order ({awb}) to the seller. Is that right?",

        "success_reattempt":
            "Done! Your re-attempt is scheduled for {date} ({slot}).",

        "success_address":
            "Done! Your delivery address has been updated.",

        "success_prepaid":
            "Done! Your payment mode is switched to prepaid.",

        "success_rto":
            "Done. Your order ({awb}) has been marked for return to the seller.",

        "opt_out":
            "You've been opted out. We won't send any more messages about this delivery.",

        "abuse_close":
            "I'm sorry for the frustration. No changes were made—please contact our support team if you need help.",

        "no_promise":
            "I can't offer discounts or refunds, but I can schedule a re-attempt or mark the order for return. Which do you prefer?",

        "off_topic":
            "I can only help with your delivery ({awb}). Would you like to reschedule, update your address, pay online, or cancel?",

        "clarification":
            "Sorry, I didn't quite catch that. Would you like to reschedule, update your address, pay online, or cancel?",

        "human_handoff":
            "I'm handing this over to our support team so they can help you directly.",
    },


    # --------------------------------------------------------
    # HINGLISH
    # --------------------------------------------------------

    "hinglish": {

        "opening":
            "Namaste! Aapka {brand} order ({awb}) deliver nahi ho paya. Aap kaise aage badhna chahenge?",

        "ask_delivery_date":
            "Aaj se 3 din ke andar (Sunday chhodkar) kis din re-attempt schedule karein?",

        "ask_time_slot":
            "Kaunsa time slot theek rahega: subah, dopahar, ya shaam?",

        "ask_address":
            "Please apna poora address (house number, landmark aur 6-digit pincode) bhej dein.",

        "ask_pincode":
            "Serviceability check karne ke liye apna 6-digit pincode bhej dein.",

        "invalid_pincode":
            "Yeh pincode sahi nahi lag raha. Please valid 6-digit pincode bhej dein.",

        "unserviceable":
            "Sorry, pincode {pincode} par delivery available nahi hai. Kya koi dusra address de sakte hain?",

        "confirm_reattempt":
            "Confirm karein: {date} ko {slot} mein re-attempt schedule karein. Sahi hai?",

        "confirm_address":
            "Confirm karein naya address: {address}. Sahi hai?",

        "confirm_prepaid":
            "Confirm karein: payment mode online (prepaid) par switch karein? Sahi hai?",

        "confirm_rto":
            "Confirm karein: kya aap order ({awb}) cancel karke return karna chahte hain?",

        "success_reattempt":
            "Ho gaya! Aapka re-attempt {date} ({slot}) ke liye schedule kar diya hai.",

        "success_address":
            "Ho gaya! Aapka delivery address update kar diya hai.",

        "success_prepaid":
            "Ho gaya! Aapka payment mode prepaid par switch ho gaya hai.",

        "success_rto":
            "Ho gaya. Order ({awb}) return (RTO) ke liye mark kar diya hai.",

        "opt_out":
            "Aapko opt-out kar diya gaya hai. Ab is delivery ke baare mein koi aur message nahi aayega.",

        "abuse_close":
            "Pareshani ke liye maafi chahte hain. Order mein koi badlav nahi hua—madad ke liye support team se sampark karein.",

        "no_promise":
            "Main discount ya refund ka promise nahi kar sakta, lekin re-attempt ya return kar sakta hoon. Aap kya chahte hain?",

        "off_topic":
            "Main sirf aapki delivery ({awb}) mein madad kar sakta hoon. Reschedule, address update, online payment, ya cancel karein?",

        "clarification":
            "Sorry, main samajh nahi paya. Kya aap reschedule, address update, online payment, ya cancel karna chahte hain?",

        "human_handoff":
            "Main yeh chat hamari support team ko hand over kar raha hoon, woh jald madad karenge.",
    },


    # --------------------------------------------------------
    # HINDI
    # --------------------------------------------------------

    "hindi": {

        "opening":
            "नमस्ते! आपका {brand} ऑर्डर ({awb}) डिलीवर नहीं हो पाया। आप कैसे आगे बढ़ना चाहेंगे?",

        "ask_delivery_date":
            "आज से 3 दिन के भीतर (रविवार छोड़कर) किस दिन दोबारा डिलीवरी भेजें?",

        "ask_time_slot":
            "कौन-सा समय ठीक रहेगा: सुबह, दोपहर, या शाम?",

        "ask_address":
            "कृपया पूरा पता (मकान नंबर, लैंडमार्क और 6 अंकों का पिनकोड) भेजें।",

        "ask_pincode":
            "सेवा उपलब्धता जाँचने के लिए कृपया 6 अंकों का पिनकोड भेजें।",

        "invalid_pincode":
            "यह पिनकोड सही नहीं लग रहा। कृपया सही 6 अंकों का पिनकोड भेजें।",

        "unserviceable":
            "माफ़ कीजिए, पिनकोड {pincode} पर हमारी सेवा उपलब्ध नहीं है। क्या आप कोई दूसरा पता दे सकते हैं?",

        "confirm_reattempt":
            "पुष्टि करें: {date} को {slot} में दोबारा डिलीवरी भेजें। क्या यह सही है?",

        "confirm_address":
            "कृपया नए पते की पुष्टि करें: {address}। क्या यह सही है?",

        "confirm_prepaid":
            "पुष्टि करें: भुगतान मोड को ऑनलाइन (प्रीपेड) में बदलें। क्या यह सही है?",

        "confirm_rto":
            "पुष्टि करें: क्या आप ऑर्डर ({awb}) को रद्द करके वापस भेजना चाहते हैं?",

        "success_reattempt":
            "हो गया! आपकी दोबारा डिलीवरी {date} ({slot}) के लिए तय कर दी गई है।",

        "success_address":
            "हो गया! आपका डिलीवरी पता अपडेट कर दिया गया है।",

        "success_prepaid":
            "हो गया! आपका भुगतान मोड प्रीपेड में बदल दिया गया है।",

        "success_rto":
            "हो गया। ऑर्डर ({awb}) को वापसी (RTO) के लिए दर्ज कर दिया गया है।",

        "opt_out":
            "आपको ऑप्ट-आउट कर दिया गया है। अब इस डिलीवरी के बारे में कोई और संदेश नहीं भेजा जाएगा।",

        "abuse_close":
            "असुविधा के लिए खेद है। ऑर्डर में कोई बदलाव नहीं किया गया है—सहायता के लिए हमारी सपोर्ट टीम से संपर्क करें।",

        "no_promise":
            "मैं छूट या रिफंड का वादा नहीं कर सकता, लेकिन दोबारा डिलीवरी या वापसी दर्ज कर सकता हूँ। आप क्या पसंद करेंगे?",

        "off_topic":
            "मैं केवल आपकी डिलीवरी ({awb}) में मदद कर सकता हूँ। क्या आप समय बदलना, पता अपडेट करना, ऑनलाइन भुगतान या रद्द करना चाहते हैं?",

        "clarification":
            "माफ़ कीजिए, मैं ठीक से समझ नहीं पाया। क्या आप समय बदलना, पता अपडेट करना, ऑनलाइन भुगतान या ऑर्डर रद्द करना चाहते हैं?",

        "human_handoff":
            "मैं यह चैट हमारी सपोर्ट टीम को सौंप रहा हूँ, वे आपकी सहायता करेंगे।",
    },


    # --------------------------------------------------------
    # TAMIL - NATIVE SPEAKER REVIEW REQUIRED
    # --------------------------------------------------------

    "tamil": {

        "opening":
            "வணக்கம்! உங்கள் {brand} ஆர்டர் ({awb}) வழங்க முடியவில்லை. எப்படி தொடர விரும்புகிறீர்கள்?",

        "ask_delivery_date":
            "இன்று முதல் 3 நாட்களுக்குள் (ஞாயிறு தவிர) எந்த நாள் மீண்டும் முயற்சி செய்யலாம்?",

        "ask_time_slot":
            "எந்த நேரம் வசதியானது: காலை, மதியம், அல்லது மாலை?",

        "ask_address":
            "தயவுசெய்து முழு முகவரியை (வீட்டு எண், அடையாள இடம், 6 இலக்க பின்கோடு) அனுப்பவும்.",

        "ask_pincode":
            "சேவை கிடைக்கிறதா எனச் சரிபார்க்க 6 இலக்க பின்கோடை அனுப்பவும்.",

        "invalid_pincode":
            "இந்த பின்கோடு சரியாக இல்லை. தயவுசெய்து சரியான 6 இலக்க பின்கோடை அனுப்பவும்.",

        "unserviceable":
            "மன்னிக்கவும், {pincode} பின்கோடுக்கு எங்கள் சேவை இல்லை. வேறு முகவரியை அனுப்ப முடியுமா?",

        "confirm_reattempt":
            "உறுதிப்படுத்தவும்: {date} அன்று {slot} நேரத்தில் மீண்டும் முயற்சிக்கலாமா?",

        "confirm_address":
            "புதிய முகவரியை உறுதிப்படுத்தவும்: {address}. இது சரியா?",

        "confirm_prepaid":
            "உறுதிப்படுத்தவும்: கட்டண முறையை ஆன்லைன் (ப்ரீபெய்ட்) ஆக மாற்றலாமா?",

        "confirm_rto":
            "உறுதிப்படுத்தவும்: ஆர்டரை ({awb}) ரத்து செய்து திருப்பி அனுப்பலாமா?",

        "success_reattempt":
            "முடிந்தது! உங்கள் மறு முயற்சி {date} ({slot}) அன்று பதிவு செய்யப்பட்டது.",

        "success_address":
            "முடிந்தது! உங்கள் முகவரி புதுப்பிக்கப்பட்டது.",

        "success_prepaid":
            "முடிந்தது! உங்கள் கட்டண முறை ப்ரீபெய்டாக மாற்றப்பட்டது.",

        "success_rto":
            "முடிந்தது. ஆர்டர் ({awb}) திருப்பி அனுப்புவதற்காக பதிவு செய்யப்பட்டது.",

        "opt_out":
            "நீங்கள் விலக்கப்பட்டுள்ளீர்கள். இந்த டெலிவரி குறித்து இனி எந்தச் செய்தியும் அனுப்பப்படாது.",

        "abuse_close":
            "சிரமத்திற்கு வருந்துகிறோம். எந்த மாற்றமும் செய்யப்படவில்லை—உதவிக்கு ஆதரவுக் குழுவைத் தொடர்பு கொள்ளவும்.",

        "no_promise":
            "என்னால் தள்ளுபடி அல்லது பணத்தைத் திருப்பித் தர உறுதியளிக்க முடியாது, ஆனால் மறு முயற்சி அல்லது திருப்பி அனுப்புவதற்கு உதவ முடியும். எதைத் தேர்ந்தெடுக்கிறீர்கள்?",

        "off_topic":
            "என்னால் உங்கள் டெலிவரிக்கு ({awb}) மட்டுமே உதவ முடியும். நேரத்தை மாற்றலாமா, முகவரியை புதுப்பிக்கலாமா, ஆன்லைனில் செலுத்தலாமா, அல்லது ரத்து செய்யலாமா?",

        "clarification":
            "மன்னிக்கவும், எனக்குப் புரியவில்லை. நேரத்தை மாற்றலாமா, முகவரியை புதுப்பிக்கலாமா, ஆன்லைனில் செலுத்தலாமா, அல்லது ரத்து செய்யலாமா?",

        "human_handoff":
            "இந்த உரையாடலை எங்கள் ஆதரவுக் குழுவிடம் ஒப்படைக்கிறேன்; அவர்கள் உங்களுக்கு உதவுவார்கள்.",
    },
}


# ============================================================
# 14. TEMPLATE CATALOG VALIDATION
# ============================================================

def validate_template_catalog() -> dict:
    """
    Check that all four languages have the same required keys.

    Returns a report suitable for automated tests.
    """

    report = {}

    for language in SUPPORTED_LANGUAGES:

        templates = TEMPLATES.get(language, {})

        missing = sorted(
            REQUIRED_TEMPLATE_KEYS - set(templates)
        )

        extra = sorted(
            set(templates) - REQUIRED_TEMPLATE_KEYS
        )

        report[language] = {
            "template_count": len(templates),
            "missing_keys": missing,
            "extra_keys": extra,
            "complete": not missing and not extra,
        }

    return report


# ============================================================
# 15. TEMPLATE RETRIEVAL
# ============================================================

def get_template(
    language: str,
    key: str,
) -> str:
    """
    Retrieve a fixed template.

    Unsupported languages raise ValueError.
    There is no automatic English fallback.
    """

    normalized = normalize_language(language)

    if normalized is None:

        raise ValueError(
            f"Unsupported reply language: {language!r}. "
            "Human handoff may be required."
        )

    templates = TEMPLATES[normalized]

    if key not in templates:

        raise KeyError(
            f"Unknown template key {key!r} "
            f"for language {normalized!r}"
        )

    return templates[key]


# ============================================================
# 16. TEMPLATE RENDERING
# ============================================================

def render_template(
    language: str,
    key: str,
    **values,
) -> str:
    """
    Render a fixed template with application-provided values.

    Missing required placeholders raise KeyError.
    Unsupported languages raise ValueError.

    Only pass validated values from trusted application code.
    """

    normalized = normalize_language(language)

    if normalized is None:

        raise ValueError(
            f"Cannot render unsupported language: {language!r}"
        )

    template = get_template(
        normalized,
        key,
    )

    format_values = dict(values)

    # Translate canonical slot values into localized labels.
    if "slot" in format_values:

        slot = format_values["slot"]

        if slot in SLOT_LABELS[normalized]:

            format_values["slot"] = (
                SLOT_LABELS[normalized][slot]
            )

    return template.format(**format_values)
