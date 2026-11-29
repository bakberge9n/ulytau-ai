from __future__ import annotations
import re
from dataclasses import dataclass

KZ_ALLOWED_LETTERS = "ABCEHKMOPTXY"

KZ_REGIONS = {
    "01": "Астана", "02": "Алматы", "03": "Акмолинская обл.", "04": "Актюбинская обл.",
    "05": "Алматинская обл.", "06": "Атырауская обл.", "07": "Западно-Казахстанская обл.",
    "08": "Жамбылская обл.", "09": "Карагандинская обл.", "10": "Костанайская обл.",
    "11": "Кызылординская обл.", "12": "Мангистауская обл.", "13": "Туркестанская обл.",
    "14": "Павлодарская обл.", "15": "Северо-Казахстанская обл.", "16": "Восточно-Казахстанская обл.",
    "17": "Шымкент", "18": "Абайская обл.", "19": "Жетысуская обл.", "20": "Ұлытау обл.",
}

LOCAL_REGIONS = {"20", "09"}

LETTER_TO_DIGIT = {"O": "0", "Q": "0", "D": "0", "I": "1", "L": "1",
                   "Z": "2", "S": "5", "B": "8", "G": "6", "T": "7", "A": "4"}
DIGIT_TO_LETTER = {v: k for k, v in {
    "0": "O", "1": "I", "2": "Z", "4": "A", "5": "S", "6": "G", "7": "T", "8": "B"}.items()}

RE_PRIVATE = re.compile(r"^(\d{3})([A-Z]{3})(\d{2})$")
RE_COMPANY = re.compile(r"^(\d{3})([A-Z]{2})(\d{2})$")
RE_TRAILER = re.compile(r"^(\d{4})([A-Z]{2})$")

@dataclass
class PlateResult:
    raw: str
    normalized: str | None
    valid: bool
    plate_type: str
    region_code: str | None
    region_name: str | None
    is_local: bool
    corrections: int

def _strip(s: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (s or "").upper())

def _fix_positional(s: str, pattern: str) -> str:
    if len(s) != len(pattern):
        return s
    out = []
    for ch, p in zip(s, pattern):
        if p == "D" and ch.isalpha():
            out.append(LETTER_TO_DIGIT.get(ch, ch))
        elif p == "L" and ch.isdigit():
            out.append(DIGIT_TO_LETTER.get(ch, ch))
        else:
            out.append(ch)
    return "".join(out)

def parse_plate(raw: str) -> PlateResult:
    s = _strip(raw)
    corrections = 0

    candidates = []
    if len(s) == 8:
        candidates.append(("private", "DDDLLLDD", RE_PRIVATE))
    if len(s) == 7:
        candidates.append(("company", "DDDLLDD", RE_COMPANY))
    if len(s) == 6:
        candidates.append(("trailer", "DDDDLL", RE_TRAILER))

    for ptype, mask, rex in candidates:
        fixed = _fix_positional(s, mask)
        corrections = sum(1 for a, b in zip(s, fixed) if a != b)
        m = rex.match(fixed)
        if not m:
            continue
        if ptype == "trailer":
            digits, letters = m.group(1), m.group(2)
            if not all(c in KZ_ALLOWED_LETTERS for c in letters):
                continue
            norm = f"{digits} {letters}"
            return PlateResult(raw, norm, True, "trailer", None, None, False, corrections)
        digits, letters, region = m.group(1), m.group(2), m.group(3)
        if not all(c in KZ_ALLOWED_LETTERS for c in letters):
            continue
        region_name = KZ_REGIONS.get(region)
        norm = f"{digits} {letters} {region}"
        return PlateResult(
            raw=raw, normalized=norm, valid=region_name is not None,
            plate_type=ptype, region_code=region, region_name=region_name,
            is_local=region in LOCAL_REGIONS, corrections=corrections,
        )

    return PlateResult(raw, None, False, "unknown", None, None, False, 0)

def is_valid_kz(raw: str) -> bool:
    return parse_plate(raw).valid
