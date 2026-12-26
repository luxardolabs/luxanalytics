"""What of a text renders: the one check for "nothing visible" that settings and forms share."""

import string
import unicodedata

_INVISIBLE_CATEGORIES = {"Cc", "Cf", "Cn", "Co", "Cs", "Me", "Mn"}
# Assigned letters and symbols that draw nothing: the Hangul fillers (U+115F, U+1160, U+3164,
# U+FFA0), the braille blank (U+2800), the object replacement character (U+FFFC) and the musical
# null notehead (U+1D159). Spaces such as U+3000 are whitespace, which `blank` strips.
_FILLERS = {
    "ᅟ",
    "ᅠ",
    "⠀",
    "ㅤ",
    "ﾠ",
    "￼",
    "\U0001d159",
}


def _blank_ranges() -> str:
    """The characters that draw nothing on their own (whitespace, controls, format characters and the
    fillers) as the inside of a regular expression's bracket: `a-b` for each run of them. NUL is left
    out: no database text holds one."""
    ranges: list[list[str]] = []
    for code in (*range(1, 0x1E000), *range(0xE0000, 0xE0100)):
        c = chr(code)
        if not (
            c.isspace() or c in _FILLERS or unicodedata.category(c) in ("Cc", "Cf")
        ):
            continue
        if ranges and ord(ranges[-1][1]) == code - 1:
            ranges[-1][1] = c
        else:
            ranges.append([c, c])
    return "".join(f"{first}-{last}" for first, last in ranges)


# Regular expressions for SQL (PostgreSQL's): a character that draws, and the text from the first of
# them to the last. A trim would compare each character with each of the set; these read a text once.
DRAWN = f"[^{_blank_ranges()}]"
DRAWN_TEXT = f"{DRAWN}(?:.*{DRAWN})?"


def visible(text: str) -> str:
    """The text without what renders as nothing: controls, format characters, unassigned and
    private code points, combining marks and the blank fillers. Whitespace stays."""
    return "".join(
        c
        for c in text
        if c in string.whitespace
        or (unicodedata.category(c) not in _INVISIBLE_CATEGORIES and c not in _FILLERS)
    )


def blank(text: str) -> bool:
    """Nothing but whitespace and invisible characters."""
    return not visible(text).strip()


def hides_characters(text: str) -> bool:
    """Holds a format character (zero-width space and joiners, word joiner, BOM, soft hyphen, the
    bidi marks, overrides and isolates) or a blank filler: what makes a text render unlike what it
    stores. Combining marks are not counted; they draw on the letter before them."""
    return any(unicodedata.category(c) == "Cf" or c in _FILLERS for c in text)
