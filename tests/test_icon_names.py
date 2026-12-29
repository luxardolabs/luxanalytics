"""Every icon a template names is a drawing: the `icon` macro draws nothing for a name it has no file
for, and leaves a gap."""

import re
from pathlib import Path

WEB = Path(__file__).parents[1] / "app" / "templates" / "web"
NAMED = re.compile(
    r"""(?:\bicon\(\s*|\bicon_name\s*=\s*|["']icon["']\s*:\s*)["']([a-z0-9-]+)["']"""
)


def _drawing(name: str) -> Path:
    kind = "solid" if name.endswith("-solid") else "outline"
    return WEB / "icons" / "hero" / kind / f"{name.removesuffix('-solid')}.svg"


def test_every_named_icon_is_a_drawing() -> None:
    named = {
        (name, str(page.relative_to(WEB)))
        for page in WEB.rglob("*.html")
        for name in NAMED.findall(page.read_text())
    }
    assert ("trash", "partials/data/person.html") in named, "control: names are found"
    assert sorted(use for use in named if not _drawing(use[0]).is_file()) == []
