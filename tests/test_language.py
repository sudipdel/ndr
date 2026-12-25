
"""
Dellivery NDR Rescue - Language Module Regression Tests

Covers:
1. Supported and unsupported language normalization.
2. English, Hinglish, Hindi and Tamil detection.
3. Banglish detection.
4. Unsupported Indian script detection.
5. Mixed-script handling.
6. Short acknowledgements.
7. TMS preference and conversation language resolution.
8. Language switching.
9. Ambiguous and unknown messages.
10. Human-handoff decisions.
11. Template completeness.
12. Template placeholder validation.
13. Multilingual template rendering.
14. Invalid input handling.
"""

import pytest
from string import Formatter

from app.language import (
    SUPPORTED_LANGUAGES,
    REQUIRED_TEMPLATE_KEYS,
    SLOT_LABELS,
    TEMPLATES,
    detect_language,
    detect_unsupported_language,
    detect_unsupported_latin_language,
    get_template,
    is_short_acknowledgement,
    normalize_language,
    normalize_unsupported_language,
    render_template,
    resolve_language,
    validate_template_catalog,
)


# ============================================================
# 1. SUPPORTED LANGUAGE NORMALIZATION
# ============================================================

def test_supported_language_normalization():

    cases = {
        "en": "english",
        "eng": "english",
        "english": "english",
        "hi": "hindi",
        "hin": "hindi",
        "hindi": "hindi",
        "ta": "tamil",
        "tam": "tamil",
        "tamil": "tamil",
        "hinglish": "hinglish",
        "hi-en": "hinglish",
        "hi-latn": "hinglish",
    }

    for source, expected in cases.items():

        assert normalize_language(source) == expected

    assert normalize_language(" EN ") == "english"
    assert normalize_language("HI") == "hindi"
    assert normalize_language(" Ta ") == "tamil"

    assert normalize_language(None) is None
    assert normalize_language("") is None
    assert normalize_language("unknown") is None


# ============================================================
# 2. UNSUPPORTED LANGUAGE NORMALIZATION
# ============================================================

def test_unsupported_language_normalization():

    cases = {
        "te": "telugu",
        "tel": "telugu",
        "telugu": "telugu",
        "kn": "kannada",
        "kan": "kannada",
        "kannada": "kannada",
        "bn": "bengali_assamese",
        "ben": "bengali_assamese",
        "bengali": "bengali_assamese",
        "as": "bengali_assamese",
        "assamese": "bengali_assamese",
        "ml": "malayalam",
        "mal": "malayalam",
        "malayalam": "malayalam",
        "gu": "gujarati",
        "guj": "gujarati",
        "gujarati": "gujarati",
        "pa": "punjabi",
        "pan": "punjabi",
        "punjabi": "punjabi",
        "or": "odia",
        "ori": "odia",
        "odia": "odia",
        "ur": "arabic_script",
    }

    for source, expected in cases.items():

        assert normalize_unsupported_language(source) == expected

    assert normalize_unsupported_language(None) is None
    assert normalize_unsupported_language("unknown") is None

    # Unsupported languages must not be normalized
    # as one of the four supported languages.

    assert normalize_language("te") is None
    assert normalize_language("bn") is None
    assert normalize_language("kn") is None


# ============================================================
# 3. ENGLISH DETECTION
# ============================================================

def test_english_detection():

    messages = [
        "I was not at home yesterday.",
        "Do you have a delivery slot?",
        "I do not want this order.",
        "Please deliver tomorrow morning.",
        "Can you send the package tomorrow?",
        "I want to change my delivery time.",
        "Please check and confirm my address.",
    ]

    for message in messages:

        assert detect_language(message) == "english", message


def test_common_english_words_do_not_trigger_hinglish():

    messages = [
        "Please log in and check your delivery.",
        "I do not want this order.",
        "Do you have a delivery slot?",
        "I need to change the delivery address.",
    ]

    for message in messages:

        assert detect_language(message) == "english", message


# ============================================================
# 4. HINGLISH DETECTION
# ============================================================

def test_hinglish_detection():

    messages = [
        "Main ghar pe nahi tha, kal bhej dena.",
        "Kal shaam ko bhej do.",
        "Haan, parso subah theek hai.",
        "Mujhe mera order chahiye.",
        "Main kal aaunga.",
        "Aaj mujhe delivery chahiye.",
    ]

    for message in messages:

        assert detect_language(message) == "hinglish", message


def test_hinglish_is_not_detected_from_generic_english_words():

    messages = [
        "Do you have a delivery slot?",
        "I do not want this order.",
        "Please log in and check your delivery.",
    ]

    for message in messages:

        assert detect_language(message) == "english"


# ============================================================
# 5. HINDI DETECTION
# ============================================================

def test_hindi_detection():

    messages = [
        "मैं कल शाम को घर पर रहूँगा।",
        "कृपया कल डिलीवरी भेजें।",
        "मुझे अपना ऑर्डर चाहिए।",
        "हाँ, कल आइए।",
        "मेरा पता गलत है।",
    ]

    for message in messages:

        assert detect_language(message) == "hindi", message


# ============================================================
# 6. TAMIL DETECTION
# ============================================================

def test_tamil_detection():

    messages = [
        "நாளை மாலை வீட்டில் இருப்பேன்.",
        "தயவுசெய்து நாளை டெலிவரி செய்யுங்கள்.",
        "எனக்கு என் ஆர்டர் வேண்டும்.",
        "எனது முகவரி தவறாக உள்ளது.",
    ]

    for message in messages:

        assert detect_language(message) == "tamil", message


# ============================================================
# 7. AMBIGUOUS LATIN-SCRIPT MESSAGES
# ============================================================

def test_ambiguous_latin_messages_are_not_guessed():

    messages = [
        "Bonjour monde",
        "Nenu repu vastanu",
        "Nenu delivery kavali",
        "Hola quiero mi paquete",
    ]

    for message in messages:

        assert detect_language(message) is None, message


# ============================================================
# 8. UNSUPPORTED SCRIPT DETECTION
# ============================================================

@pytest.mark.parametrize(
    "message,expected",
    [
        (
            "రేపు సాయంత్రం పంపండి",
            "telugu",
        ),
        (
            "నాకు రేపు డెలివరీ కావాలి",
            "telugu",
        ),
        (
            "ನನಗೆ ನಾಳೆ ಡೆಲಿವರಿ ಬೇಕು",
            "kannada",
        ),
        (
            "আমার কাল বাড়িতে থাকব",
            "bengali_assamese",
        ),
        (
            "எனக்கு",
            None,
        ),
        (
            "എനിക്ക് നാളെ ഡെലിവറി വേണം",
            "malayalam",
        ),
        (
            "મને કાલે ડિલિવરી જોઈએ",
            "gujarati",
        ),
        (
            "ਮੈਨੂੰ ਕੱਲ੍ਹ ਡਿਲੀਵਰੀ ਚਾਹੀਦੀ ਹੈ",
            "punjabi",
        ),
        (
            "ମୋତେ କାଲି ଡେଲିଭରି ଦରକାର",
            "odia",
        ),
        (
            "مجھے کل ڈیلیوری چاہیے",
            "arabic_script",
        ),
    ],
)
def test_unsupported_script_detection(message, expected):

    assert detect_unsupported_language(message) == expected


def test_english_words_with_unsupported_script():

    message = "Please deliver tomorrow నాకు"

    assert detect_unsupported_language(message) == "telugu"

    assert detect_language(message) is None


def test_multiple_unsupported_scripts():

    message = "ನಮಸ್ಕಾರ నమస్కారం"

    assert detect_unsupported_language(
        message
    ) == "multiple_unsupported_scripts"


def test_supported_scripts_are_not_unsupported():

    assert detect_unsupported_language(
        "मैं कल आऊँगा।"
    ) is None

    assert detect_unsupported_language(
        "நாளை வருவேன்."
    ) is None


# ============================================================
# 9. BANGLISH DETECTION
# ============================================================

def test_banglish_detection():

    messages = [
        "Ami kal ashbo",
        "Apni kemon achen?",
        "Amar parcel kothay?",
        "Ami barite thakbo",
    ]

    for message in messages:

        assert detect_unsupported_latin_language(
            message
        ) == "bengali_assamese", message


def test_banglish_is_not_misclassified_as_hinglish():

    message = "Ami kal ashbo"

    assert detect_language(message) is None

    assert detect_unsupported_latin_language(
        message
    ) == "bengali_assamese"


def test_hinglish_is_not_misclassified_as_banglish():

    messages = [
        "Main kal aaunga",
        "Main ghar pe nahi tha",
        "Kal shaam ko bhej dena",
        "Mujhe mera order chahiye",
    ]

    for message in messages:

        assert detect_unsupported_latin_language(
            message
        ) is None, message


def test_english_is_not_misclassified_as_banglish():

    messages = [
        "I want my parcel tomorrow",
        "Please deliver my order",
        "Can you change the delivery slot?",
    ]

    for message in messages:

        assert detect_unsupported_latin_language(
            message
        ) is None, message


def test_single_bengali_indicator_is_not_enough():

    # One shared or ambiguous word should not trigger
    # an unsupported-language handoff.

    assert detect_unsupported_latin_language(
        "Ami"
    ) is None

    assert detect_unsupported_latin_language(
        "Kal"
    ) is None


# ============================================================
# 10. MIXED SUPPORTED SCRIPTS
# ============================================================

def test_english_and_hindi_mixed_text():

    message = "Please कल delivery भेजें."

    assert detect_language(message) == "hindi"


def test_english_and_tamil_mixed_text():

    message = "Please நாளை deliver செய்யுங்கள்."

    assert detect_language(message) == "tamil"


def test_hindi_and_tamil_mixed_text_is_ambiguous():

    message = "नमस्ते வணக்கம்"

    assert detect_language(message) is None

    assert resolve_language(
        text=message,
        preferred_language="hi",
    ) == (
        "unsupported",
        "mixed_supported_scripts",
    )


# ============================================================
# 11. SHORT ACKNOWLEDGEMENTS
# ============================================================

@pytest.mark.parametrize(
    "message",
    [
        "OK",
        "Okay!",
        "Yes.",
        "No.",
        "Sure",
        "Thank you.",
        "Correct!",
        "Haan",
        "हाँ",
        "हां",
        "नहीं",
        "ठीक है",
        "ஆம்",
        "இல்லை",
        "சரி",
        "ஆமாம்",
        "நன்றி",
    ],
)
def test_short_acknowledgements(message):

    assert is_short_acknowledgement(message)


def test_substantive_messages_are_not_acknowledgements():

    messages = [
        "I want delivery tomorrow.",
        "Main ghar pe nahi tha.",
        "मुझे कल डिलीवरी चाहिए।",
        "நாளை வருவேன்.",
    ]

    for message in messages:

        assert not is_short_acknowledgement(message)


# ============================================================
# 12. INITIAL TMS LANGUAGE PREFERENCE
# ============================================================

@pytest.mark.parametrize(
    "preference,expected",
    [
        ("en", "english"),
        ("hi", "hindi"),
        ("ta", "tamil"),
        ("hinglish", "hinglish"),
    ],
)
def test_initial_tms_preference(preference, expected):

    assert resolve_language(
        text=None,
        preferred_language=preference,
        previous_language=None,
    ) == (
        expected,
        "preferred",
    )


def test_null_preference_uses_detected_hinglish():

    assert resolve_language(
        text="Main ghar pe nahi tha, kal bhej dena.",
        preferred_language=None,
    ) == (
        "hinglish",
        "detected",
    )


def test_null_preference_uses_detected_hindi():

    assert resolve_language(
        text="मैं कल आऊँगा।",
        preferred_language=None,
    ) == (
        "hindi",
        "detected",
    )


def test_null_preference_uses_detected_tamil():

    assert resolve_language(
        text="நாளை வருவேன்.",
        preferred_language=None,
    ) == (
        "tamil",
        "detected",
    )


# ============================================================
# 13. LANGUAGE SWITCHING
# ============================================================

def test_english_overrides_hindi_preference():

    assert resolve_language(
        text="Please deliver tomorrow morning.",
        preferred_language="hi",
        previous_language="hindi",
    ) == (
        "english",
        "detected",
    )


def test_hinglish_overrides_english_preference():

    assert resolve_language(
        text="Kal shaam ko bhej dena.",
        preferred_language="en",
        previous_language="english",
    ) == (
        "hinglish",
        "detected",
    )


def test_hindi_overrides_english_preference():

    assert resolve_language(
        text="मुझे कल डिलीवरी चाहिए।",
        preferred_language="en",
        previous_language="english",
    ) == (
        "hindi",
        "detected",
    )


def test_tamil_overrides_hindi_preference():

    assert resolve_language(
        text="நாளை மாலை வருங்கள்.",
        preferred_language="hi",
        previous_language="hindi",
    ) == (
        "tamil",
        "detected",
    )


# ============================================================
# 14. PREVIOUS LANGUAGE RETENTION
# ============================================================

def test_ok_retains_previous_language():

    assert resolve_language(
        text="OK",
        preferred_language="en",
        previous_language="hindi",
    ) == (
        "hindi",
        "previous",
    )


def test_tamil_acknowledgement_retains_previous_language():

    assert resolve_language(
        text="சரி",
        preferred_language="hi",
        previous_language="tamil",
    ) == (
        "tamil",
        "previous",
    )


def test_hindi_acknowledgement_retains_previous_language():

    assert resolve_language(
        text="ठीक है",
        preferred_language="en",
        previous_language="hindi",
    ) == (
        "hindi",
        "previous",
    )


def test_acknowledgement_uses_tms_preference_without_previous():

    assert resolve_language(
        text="Okay",
        preferred_language="ta",
        previous_language=None,
    ) == (
        "tamil",
        "preferred",
    )


def test_acknowledgement_without_context_defaults_to_english():

    assert resolve_language(
        text="OK",
        preferred_language=None,
        previous_language=None,
    ) == (
        "english",
        "default",
    )


# ============================================================
# 15. UNCERTAIN MESSAGE FALLBACK
# ============================================================

def test_uncertain_message_retains_previous_language():

    assert resolve_language(
        text="Bonjour monde",
        preferred_language="hi",
        previous_language="english",
    ) == (
        "english",
        "previous_uncertain",
    )


def test_uncertain_message_uses_preference_without_previous():

    assert resolve_language(
        text="Bonjour monde",
        preferred_language="hi",
        previous_language=None,
    ) == (
        "hindi",
        "preferred_uncertain",
    )


def test_unknown_latin_without_context_requires_handoff():

    assert resolve_language(
        text="Bonjour monde",
        preferred_language=None,
        previous_language=None,
    ) == (
        "unsupported",
        "unrecognized_latin",
    )


def test_unknown_romanized_telugu_with_context_is_uncertain():

    assert resolve_language(
        text="Nenu repu vastanu",
        preferred_language="hi",
        previous_language="english",
    ) == (
        "english",
        "previous_uncertain",
    )


def test_unknown_romanized_telugu_without_context_requires_handoff():

    assert resolve_language(
        text="Nenu repu vastanu",
        preferred_language=None,
        previous_language=None,
    ) == (
        "unsupported",
        "unrecognized_latin",
    )


# ============================================================
# 16. BANGLISH HUMAN HANDOFF
# ============================================================

def test_banglish_overrides_tms_and_previous_language():

    assert resolve_language(
        text="Ami kal ashbo",
        preferred_language="hi",
        previous_language="english",
    ) == (
        "unsupported",
        "unsupported_latin:bengali_assamese",
    )


def test_second_banglish_example_requires_handoff():

    assert resolve_language(
        text="Apni kemon achen?",
        preferred_language="en",
        previous_language="hindi",
    ) == (
        "unsupported",
        "unsupported_latin:bengali_assamese",
    )


# ============================================================
# 17. UNSUPPORTED LANGUAGE HANDOFF
# ============================================================

@pytest.mark.parametrize(
    "message,reason",
    [
        (
            "రేపు సాయంత్రం పంపండి",
            "unsupported_script:telugu",
        ),
        (
            "ನನಗೆ ನಾಳೆ ಡೆಲಿವರಿ ಬೇಕು",
            "unsupported_script:kannada",
        ),
        (
            "আমার কাল বাড়িতে থাকব",
            "unsupported_script:bengali_assamese",
        ),
        (
            "എനിക്ക് നാളെ ഡെലിവറി വേണം",
            "unsupported_script:malayalam",
        ),
    ],
)
def test_unsupported_script_overrides_all_preferences(
    message,
    reason,
):

    assert resolve_language(
        text=message,
        preferred_language="hi",
        previous_language="english",
    ) == (
        "unsupported",
        reason,
    )


def test_unsupported_tms_preference_requires_handoff():

    assert resolve_language(
        text=None,
        preferred_language="te",
        previous_language=None,
    ) == (
        "unsupported",
        "preferred_unsupported:telugu",
    )


def test_unsupported_previous_language_is_not_silently_changed():

    assert resolve_language(
        text="OK",
        preferred_language="en",
        previous_language="telugu",
    ) == (
        "unsupported",
        "previous_unsupported:telugu",
    )


# ============================================================
# 18. TEMPLATE COMPLETENESS
# ============================================================

def test_template_languages_match_supported_languages():

    assert set(TEMPLATES.keys()) == SUPPORTED_LANGUAGES


def test_all_languages_have_all_required_templates():

    report = validate_template_catalog()

    assert set(report.keys()) == SUPPORTED_LANGUAGES

    for language, information in report.items():

        assert information["complete"] is True, (
            f"Incomplete templates for {language}: {information}"
        )

        assert information["missing_keys"] == []

        assert information["extra_keys"] == []

        assert set(TEMPLATES[language]) == REQUIRED_TEMPLATE_KEYS


def test_all_languages_have_equal_template_counts():

    counts = {
        language: len(templates)
        for language, templates in TEMPLATES.items()
    }

    assert len(set(counts.values())) == 1

    assert all(
        count == len(REQUIRED_TEMPLATE_KEYS)
        for count in counts.values()
    )


# ============================================================
# 19. TEMPLATE PLACEHOLDER VALIDATION
# ============================================================

DUMMY_VALUES = {
    "brand": "Wakefit",
    "awb": "TEST123",
    "date": "2026-12-26",
    "slot": "evening",
    "address": "Test Address",
    "pincode": "560038",
}


def test_all_template_placeholders_are_supported():

    available_fields = set(DUMMY_VALUES)

    for language, templates in TEMPLATES.items():

        for key, template in templates.items():

            required_fields = {
                field
                for _, field, _, _ in Formatter().parse(template)
                if field is not None
            }

            missing = required_fields - available_fields

            assert not missing, (
                f"{language}.{key} has unsupported placeholders: "
                f"{missing}"
            )


def test_every_template_can_be_rendered():

    for language, templates in TEMPLATES.items():

        for key in templates:

            message = render_template(
                language,
                key,
                **DUMMY_VALUES,
            )

            assert isinstance(message, str)

            assert message.strip(), (
                f"Empty template: {language}.{key}"
            )


# ============================================================
# 20. LOCALIZED SLOT RENDERING
# ============================================================

@pytest.mark.parametrize(
    "language,expected",
    [
        ("english", "evening"),
        ("hinglish", "shaam"),
        ("hindi", "शाम"),
        ("tamil", "மாலை"),
    ],
)
def test_evening_slot_localization(language, expected):

    message = render_template(
        language,
        "confirm_reattempt",
        date="2026-12-26",
        slot="evening",
    )

    assert "2026-12-26" in message

    assert expected in message


def test_all_languages_have_complete_slot_labels():

    expected_slots = {
        "morning",
        "afternoon",
        "evening",
    }

    assert set(SLOT_LABELS) == SUPPORTED_LANGUAGES

    for language, labels in SLOT_LABELS.items():

        assert set(labels) == expected_slots


# ============================================================
# 21. TEMPLATE ERROR HANDLING
# ============================================================

def test_language_aliases_work_for_template_retrieval():

    assert get_template(
        "en",
        "opening",
    ) == get_template(
        "english",
        "opening",
    )

    assert get_template(
        "hi",
        "opening",
    ) == get_template(
        "hindi",
        "opening",
    )


def test_unsupported_language_cannot_get_template():

    with pytest.raises(ValueError):

        get_template(
            "telugu",
            "opening",
        )


def test_unknown_language_cannot_be_rendered():

    with pytest.raises(ValueError):

        render_template(
            "unknown",
            "opening",
        )


def test_unsupported_language_code_cannot_get_template():

    with pytest.raises(ValueError):

        get_template(
            "bn",
            "opening",
        )


def test_unknown_template_key_raises_error():

    with pytest.raises(KeyError):

        get_template(
            "english",
            "missing_key",
        )


def test_missing_template_placeholder_raises_error():

    with pytest.raises(KeyError):

        render_template(
            "english",
            "confirm_reattempt",
        )


# ============================================================
# 22. INVALID INPUT HANDLING
# ============================================================

def test_empty_and_none_inputs():

    assert detect_language("") is None
    assert detect_language(None) is None

    assert detect_unsupported_language("") is None
    assert detect_unsupported_language(None) is None

    assert detect_unsupported_latin_language("") is None
    assert detect_unsupported_latin_language(None) is None

    assert is_short_acknowledgement("") is False
    assert is_short_acknowledgement(None) is False


def test_empty_message_uses_available_preference():

    assert resolve_language(
        text="",
        preferred_language="hi",
        previous_language=None,
    ) == (
        "hindi",
        "preferred",
    )


def test_empty_message_without_preference_defaults_to_english():

    assert resolve_language(
        text=None,
        preferred_language=None,
        previous_language=None,
    ) == (
        "english",
        "default",
    )


def test_unknown_numeric_message_does_not_crash():

    assert detect_language("123456") is None

    assert resolve_language(
        text="123456",
        preferred_language="en",
        previous_language=None,
    ) == (
        "english",
        "preferred_uncertain",
    )