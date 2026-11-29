from __future__ import annotations
import re
from dataclasses import dataclass
from string import ascii_uppercase

# Current Kazakhstan civil series use the Latin alphabet, not the 12 letters
# shared by Russian and Latin lettering. See the dated sources and scope in
# docs/KZ_FORMATS.md. This is a format check, never a registration lookup.
KZ_ALLOWED_LETTERS = ascii_uppercase

KZ_REGIONS = {
    "01": "Астана", "02": "Алматы", "03": "Акмолинская обл.", "04": "Актюбинская обл.",
    "05": "Алматинская обл.", "06": "Атырауская обл.", "07": "Западно-Казахстанская обл.",
    "08": "Жамбылская обл.", "09": "Карагандинская обл.", "10": "Костанайская обл.",
    "11": "Кызылординская обл.", "12": "Мангистауская обл.", "13": "Туркестанская обл.",
    "14": "Павлодарская обл.", "15": "Северо-Казахстанская обл.", "16": "Восточно-Казахстанская обл.",
    "17": "Шымкент", "18": "Абайская обл.", "19": "Жетысуская обл.", "20": "Ұлытау обл.",
}

LOCAL_REGIONS = {"20", "09"}

# Retain only the existing O/0 ambiguity, explicitly marked as a repair. Broad
# substitutions (D/Q -> 0, G -> 6, A -> 4, etc.) can create another identity.
LETTER_TO_DIGIT = {"O": "0"}
DIGIT_TO_LETTER = {"0": "O"}
MAX_OCR_CORRECTIONS = 2
MAX_RAW_LENGTH = 128

RE_PRIVATE = re.compile(r"^([0-9]{3})([A-Z]{3})([0-9]{2})$")
RE_COMPANY = re.compile(r"^([0-9]{3})([A-Z]{2})([0-9]{2})$")
FORMATS = (("private", "DDDLLLDD", RE_PRIVATE), ("company", "DDDLLDD", RE_COMPANY))

@dataclass
class PlateResult:
    raw: str | None
    normalized: str | None
    valid: bool
    plate_type: str
    region_code: str | None
    region_name: str | None
    is_local: bool
    corrections: int
    parse_status: str = "unsupported_format"

    @property
    def is_exact(self) -> bool:
        """Supported syntax without OCR substitutions; case/spacing may differ."""
        return self.valid and self.parse_status == "exact"

    @property
    def requires_review(self) -> bool:
        return not self.is_exact


def _compact(raw: str) -> str | None:
    # Never delete unrecognized symbols to manufacture a different identifier.
    # ASCII casing is deliberate: Unicode upper() can expand e.g. ß into SS.
    compact = []
    for character in raw:
        if "a" <= character <= "z":
            compact.append(character.upper())
        elif character in KZ_ALLOWED_LETTERS or "0" <= character <= "9":
            compact.append(character)
        elif character.isspace() or character == "-":
            continue
        else:
            return None
    return "".join(compact)

def _fix_positional(s: str, pattern: str) -> str:
    if len(s) != len(pattern):
        return s
    out = []
    for ch, p in zip(s, pattern):
        if p == "D":
            out.append(LETTER_TO_DIGIT.get(ch, ch))
        elif p == "L":
            out.append(DIGIT_TO_LETTER.get(ch, ch))
        else:
            out.append(ch)
    return "".join(out)

def _matched(raw, ptype, match, corrections=0) -> PlateResult:
    digits, letters, region = match.groups()
    region_name = KZ_REGIONS.get(region)
    return PlateResult(
        raw=raw, normalized=f"{digits} {letters} {region}",
        valid=region_name is not None, plate_type=ptype,
        region_code=region, region_name=region_name,
        is_local=region in LOCAL_REGIONS, corrections=corrections,
        parse_status=("unknown_region" if region_name is None else
                      "ocr_repaired" if corrections else "exact"),
    )


def parse_plate(raw: str | None, *, allow_ocr_correction: bool = True) -> PlateResult:
    """Parse supported current civil layouts, preserving the original OCR text.

    valid means supported syntax and a known region only. It does not prove
    issuance, owner category, authenticity, or correct recognition. Unknown
    historical/special forms remain raw candidates for operator review.
    """
    def unsupported(status="unsupported_format"):
        return PlateResult(raw, None, False, "unknown", None, None, False, 0, status)

    if not isinstance(raw, str) or not raw or len(raw) > MAX_RAW_LENGTH:
        return unsupported()
    compact = _compact(raw)
    if compact is None:
        return unsupported("invalid_characters")

    # A legitimate series must win before any OCR substitution is attempted.
    for ptype, _mask, pattern in FORMATS:
        match = pattern.fullmatch(compact)
        if match:
            return _matched(raw, ptype, match)

    if allow_ocr_correction:
        for ptype, mask, pattern in FORMATS:
            if len(compact) != len(mask):
                continue
            repaired = _fix_positional(compact, mask)
            corrections = sum(a != b for a, b in zip(compact, repaired))
            if not 1 <= corrections <= MAX_OCR_CORRECTIONS:
                continue
            match = pattern.fullmatch(repaired)
            if match:
                return _matched(raw, ptype, match, corrections)

    return unsupported()


def is_valid_kz(raw: str | None, *, allow_ocr_correction: bool = True) -> bool:
    return parse_plate(raw, allow_ocr_correction=allow_ocr_correction).valid
