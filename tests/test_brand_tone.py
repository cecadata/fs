"""The tone lock of the screens, held against `cli/screens/brand.py`.

The screens speak in one voice: a teal accent, plain capitals, one-word
literal labels, and no kanji, no fantasy nouns, no mascots. `brand.py` is the
drawing every screen shares, so a break of the tone there is a break on every
screen. This file reads its source and what it draws.
"""

from __future__ import annotations

import colorsys
import re
from pathlib import Path

import pytest
from rich.color import ColorType
from rich.style import Style
from rich.text import Text

from fabricsensei.cli import tokens
from fabricsensei.cli.screens import brand
from fabricsensei.core.profiles import PILL_ROUNDED

SOURCE = Path(brand.__file__).read_text(encoding="utf-8")

#: The hue band, in degrees, a teal of the palette sits in.
TEAL_HUE = (160.0, 180.0)

#: Kanji and the scripts around it, by code point: CJK symbols, kana, the
#: unified ideographs and extension A, the compatibility ideographs, the
#: fullwidth forms. Plus the torii gate the print commands once drew.
CJK = [
    (0x3000, 0x303F),
    (0x3040, 0x30FF),
    (0x3400, 0x4DBF),
    (0x4E00, 0x9FFF),
    (0xF900, 0xFAFF),
    (0xFF00, 0xFFEF),
]
TORII = 0x26E9

#: Nouns of a fantasy or a costume. The product's own name is not one.
FANTASY = {
    "blade", "dojo", "dragon", "guardian", "katana", "kingdom", "magic",
    "mascot", "mystic", "ninja", "oracle", "potion", "quest", "realm",
    "ronin", "rune", "samurai", "scroll", "shogun", "shrine", "shuriken",
    "spell", "sword", "temple", "torii", "warrior", "wizard",
}  # fmt: skip


@pytest.fixture(autouse=True)
def plain_world(monkeypatch: pytest.MonkeyPatch):
    """Colour on, the default pill, and the pill put back on the way out."""
    monkeypatch.delenv("NO_COLOR", raising=False)
    brand.use_pill(PILL_ROUNDED)
    yield
    brand.use_pill(PILL_ROUNDED)


def drawings() -> dict[str, Text]:
    """What `brand.py` draws, one of each, on a small fleet with a failure."""
    sub = Text("every client", style="dim")
    frame = brand.mini_frame(
        "fs · radar",
        Text("R A D A R", style=f"bold {tokens.TEAL}"),
        sub,
        [("4", "clients"), ("28", "items"), ("76%", "healthy")],
        [["clients"], ["workspaces"], ["items"], ["healthy"]],
        bad_share=0.25,
        empty=False,
    )
    return {
        "pill on": brand.pill("Radar", True, 8),
        "pill off": brand.pill("Blip", False, 8),
        "meter": brand.meter(26, 0.25),
        "empty meter": brand.meter(26, 0.0, empty=True),
        "screen mark": brand.screen_mark(),
        "print mark": brand.mark(),
        "mini frame": frame,
        "narrow frame": brand.mini_frame(
            "fs · radar", Text("R A D A R"), sub, [("4", "clients")],
            [["clients"]], bad_share=0.0, empty=False, line=60,
        ),
    }  # fmt: skip


def colours(text: Text) -> set[str]:
    """Every colour a drawing carries, ink and ground, on the text and its
    spans: a hex colour upper case, any other colour by its name ("green",
    "default", "color(34)"), so a named colour cannot pass for no colour."""
    found: set[str] = set()
    for raw in [text.style, *(span.style for span in text.spans)]:
        style = raw if isinstance(raw, Style) else Style.parse(str(raw))
        for colour in (style.color, style.bgcolor):
            if colour is None:
                continue
            if colour.type == ColorType.TRUECOLOR and colour.triplet is not None:
                found.add(colour.triplet.hex.upper())
            else:
                found.add(colour.name)
    return found


def hue(hex_: str) -> float:
    r, g, b = (int(hex_[i : i + 2], 16) / 255 for i in (1, 3, 5))
    return colorsys.rgb_to_hsv(r, g, b)[0] * 360


def is_cjk(ch: str) -> bool:
    point = ord(ch)
    return point == TORII or any(low <= point <= high for low, high in CJK)


# -- one accent -----------------------------------------------------------


def test_a_screen_drawing_has_one_accent_and_red_only_for_a_failure() -> None:
    """A screen draws one teal; the meter's failed share is the one red.
    The print mark keeps its teal gradient: every shade a teal hue. The only
    named colours are the terminal's own ground and the pill's ink."""
    for name, text in drawings().items():
        found = colours(text)
        named = {c for c in found if not c.startswith("#")}
        assert named <= {"default", tokens.PILL_INK}, (name, named)
        found -= named
        if name == "print mark":
            assert {tokens.TEAL_LIGHT, tokens.TEAL_DEEP} <= found, (name, found)
            off = {c for c in found if not TEAL_HUE[0] <= hue(c) <= TEAL_HUE[1]}
            assert not off, (name, off)
        elif name in ("meter", "mini frame"):
            assert found == {tokens.TEAL, tokens.KPI_BAD}, (name, found)
        else:
            assert found <= {tokens.TEAL}, (name, found)


def test_no_color_draws_plain_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    assert brand.caps() == brand.SQUARE_CAPS
    assert brand.pill("Radar", True).plain.startswith(" "), "a plain cell"


# -- no kanji, no fantasy nouns -------------------------------------------


def test_no_kanji_in_the_source_or_in_a_drawing() -> None:
    # The control: the ranges are real code points, not an empty test.
    assert is_cjk(chr(0x5148)) and is_cjk(chr(TORII)) and is_cjk(chr(0x30A2))
    assert not is_cjk("A") and not is_cjk(chr(0x28FF)), "braille is the mark"
    found = {ch for ch in SOURCE if is_cjk(ch)}
    for name, text in drawings().items():
        found |= {f"{name}: {ch}" for ch in text.plain if is_cjk(ch)}
    assert not found, sorted(found)


def test_no_fantasy_noun_in_the_source_or_in_a_drawing() -> None:
    words = set(re.findall(r"[a-z]+", SOURCE.lower()))
    for text in drawings().values():
        words |= set(re.findall(r"[a-z]+", text.plain.lower()))
    assert not words & FANTASY, sorted(words & FANTASY)
