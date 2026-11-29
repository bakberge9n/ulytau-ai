"""Format and identity safety, not an OCR accuracy or registration benchmark.

Synthetic examples follow ST RK 986-2022 type 1/1A structures and the МВД
region appendix. Sources and deliberately unsupported forms: docs/KZ_FORMATS.md.
No photographed registration number or customer image is included here.
"""
import string

import pytest

from backend.app.pipeline.kz_plate import parse_plate


@pytest.mark.parametrize("letter", string.ascii_uppercase)
def test_current_civil_formats_preserve_each_latin_letter(letter):
    private = parse_plate(f"123 {letter * 3} 01")
    company = parse_plate(f"123 {letter * 2} 20")
    assert private.valid and private.plate_type == "private"
    assert private.normalized == f"123 {letter * 3} 01"
    assert company.valid and company.plate_type == "company"
    assert company.normalized == f"123 {letter * 2} 20"
    assert private.corrections == company.corrections == 0


@pytest.mark.parametrize("region", [f"{number:02d}" for number in range(1, 21)])
def test_published_current_region_codes(region):
    result = parse_plate("123 DGQ " + region)
    assert result.valid
    assert result.region_code == region
    assert result.region_name


@pytest.mark.parametrize("region", ["00", "21", "99"])
def test_unknown_region_is_kept_for_review_without_declaring_a_valid_plate(region):
    raw = "123 DGQ " + region
    result = parse_plate(raw)
    assert not result.valid
    assert result.raw == raw
    assert result.normalized == raw
    assert result.plate_type == "private"
    assert result.region_code == region
    assert result.region_name is None
    assert result.parse_status == "unknown_region"
    assert result.requires_review


def test_exact_and_ocr_repaired_results_are_distinguishable():
    exact = parse_plate(" 123-dgq-01 \n")
    assert exact.valid and exact.is_exact
    assert not exact.requires_review
    assert exact.parse_status == "exact"
    assert exact.normalized == "123 DGQ 01"
    assert exact.raw == " 123-dgq-01 \n"

    repaired = parse_plate("6O9BAK2O")
    assert repaired.valid and not repaired.is_exact
    assert repaired.requires_review
    assert repaired.parse_status == "ocr_repaired"
    assert repaired.normalized == "609 BAK 20"
    assert repaired.raw == "6O9BAK2O" and repaired.corrections == 2


def test_strict_format_check_does_not_repair_the_input():
    result = parse_plate("6O9BAK2O", allow_ocr_correction=False)
    assert not result.valid and result.normalized is None
    assert result.raw == "6O9BAK2O"
    assert parse_plate("609 BAK 20", allow_ocr_correction=False).valid


def test_zero_to_letter_repair_is_explicit_and_preserves_the_raw_reading():
    result = parse_plate("689 B0K 20")
    assert result.valid and result.normalized == "689 BOK 20"
    assert result.corrections == 1 and result.parse_status == "ocr_repaired"
    assert result.raw == "689 B0K 20"


@pytest.mark.parametrize("raw", [
    "6D9BAK20", "6Q9BAK20", "G89BAK20", "I23ABC01", "U23ABC01",
    "123A8C01", "OOOABC2O",
])
def test_different_letters_and_repeated_guesses_do_not_manufacture_an_identity(raw):
    result = parse_plate(raw)
    assert not result.valid and result.normalized is None
    assert result.raw == raw and result.corrections == 0


@pytest.mark.parametrize("raw", [
    "D123AB", "O123AB", "A123AAM", "M123ABN", "F123AB", "1234AB",
    "H012301", "BS12301", "PROTOCOL", "KZ123ABC01",
])
def test_unsupported_historical_and_special_candidates_are_not_rewritten(raw):
    result = parse_plate(raw)
    assert not result.valid
    assert result.raw == raw
    assert result.normalized is None and result.plate_type == "unknown"
    assert result.parse_status == "unsupported_format"
    assert result.corrections == 0 and result.requires_review


@pytest.mark.parametrize("raw", [
    "123ABЖC01", "12🙂3ABC01", "12/3ABC01", "123A?BC01", "123Aß01",
    "１２３ABC01", "123ABC01\x00",
])
def test_unknown_characters_are_not_deleted_to_make_a_supported_plate(raw):
    result = parse_plate(raw)
    assert not result.valid
    assert result.raw == raw and result.normalized is None
    assert result.parse_status == "invalid_characters"


def test_empty_and_excessive_inputs_are_not_candidates():
    assert not parse_plate("").valid
    assert not parse_plate(None).valid
    raw = " " * 1000 + "123ABC01"
    result = parse_plate(raw)
    assert not result.valid and result.raw == raw
