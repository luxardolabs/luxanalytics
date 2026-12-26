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

# What SQL trims off a label before it is counted: whitespace, the fillers, the soft hyphen and the
# format characters from U+2000 on (those before it, such as the Arabic number signs, can draw).
BLANK_CHARACTERS = "".join(
    c
    for c in map(chr, [*range(1, 0x3001), 0x3164, 0xFEFF, 0xFFA0, 0xFFFC, 0x1D159])
    if c.isspace()
    or c in _FILLERS
    or c == "\u00ad"
    or (c >= "\u2000" and unicodedata.category(c) == "Cf")
)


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
