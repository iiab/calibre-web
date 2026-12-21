"""Unit tests for ISO 639 display-name lookups."""

import pytest
from babel import Locale

from cps import isoLanguages

EN = Locale.parse("en")
FR = Locale.parse("fr")


@pytest.mark.parametrize(
    ("code", "expected_name"),
    [
        ("cie", "Cineni"),
        ("dgh", "Dghwede"),
    ],
)
def test_iso639_3_names_missing_from_translation_table(code, expected_name):
    """Valid ISO 639-3 codes absent from the generated table still resolve."""
    assert isoLanguages.get_language_name(EN, code) == expected_name


def test_translated_table_name_takes_precedence_over_fallback():
    """The generated translations must win over the generic fallback."""
    assert isoLanguages.get_language_name(FR, "eng") == "anglais"
    assert isoLanguages.get_language_name(EN, "ell") == "Greek; Modern (1453-)"


def test_locale_without_fallback_name_uses_english_fallback():
    """A missing code falls back to its ISO 639-3 English name in any locale."""
    assert isoLanguages.get_language_name(FR, "cie") == "Cineni"


@pytest.mark.parametrize(
    ("name", "expected_codes"),
    [
        ("Cineni", ["cie"]),
        ("Dghwede", ["dgh"]),
    ],
)
def test_fallback_names_resolve_to_codes(name, expected_codes):
    """Names supplied by the fallback round-trip back to their codes."""
    assert isoLanguages.get_language_code_from_name(EN, [name]) == expected_codes


def test_fallback_codes_are_valid_for_upload():
    """Codes supplied by the fallback survive upload-mode validation."""
    assert isoLanguages.get_valid_language_codes_from_code(EN, ["cie", "dgh"]) == [
        "cie",
        "dgh",
    ]


def test_unknown_code_still_returns_unknown():
    """The fallback does not make genuinely unknown codes valid."""
    assert isoLanguages.get_language_name(EN, "zzzz") == "Unknown"


@pytest.mark.parametrize(
    ("locale", "name", "expected_code"),
    [
        ("fr", "mongol", "mon"),
        ("hu", "roma", "rom"),
    ],
)
def test_translated_name_wins_over_english_fallback_collision(locale, name, expected_code):
    """A prefilled localized name must resolve to its own code, not a fallback-only code."""
    assert isoLanguages.get_language_code_from_name(Locale.parse(locale), [name]) == [expected_code]


def test_typeahead_keeps_translated_names_ahead_of_fallback():
    """Translated entries come first, so prefix matches keep the common language."""
    names = list(isoLanguages.get_language_names(EN).values())
    assert names.index("Korean") < names.index("Koronadal Blaan")


@pytest.mark.parametrize("code", ["kan", "arg"])
def test_names_with_stray_whitespace_round_trip(code):
    """A name taken from the table must resolve back to its code when saved."""
    locale = Locale.parse("ko") if code == "kan" else Locale.parse("el")
    name = isoLanguages.get_language_name(locale, code)
    assert isoLanguages.get_language_code_from_name(locale, [name]) == [code]


def test_bibliographic_code_maps_to_alpha_3():
    """MARC bibliographic codes are normalised to the ISO 639-3 code."""
    assert isoLanguages.get_lang3("ger") == "deu"
    assert isoLanguages.get_valid_language_codes_from_code(EN, [isoLanguages.get_lang3("ger")]) == ["deu"]


def test_part1_falls_back_to_part3_without_alpha_2():
    """Codes without an ISO 639-1 equivalent return their 3-letter code instead of failing."""
    assert isoLanguages.get_part1_or_part3("deu") == "de"
    assert isoLanguages.get_part1_or_part3("cmn") == "cmn"
