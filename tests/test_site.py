"""The site content of the CLI: `site/` holds what fabricsensei.com shows.

The site repo copies these files at build time (`site/README.md` names each
source and its site path). So the content is held here, to the code:

- Every link of a page resolves: a site path of the table in `site/README.md`
  whose source is a file of this repo, and a `#part` names a heading of it.
- Every `fs` line a page names is a command line the typer tree takes, and no
  page names an old command.
- The Microsoft disclaimer of `site/disclaimer.md` ends `cli.md` and `docs.md`.
- `site/llms.txt` has the llms.txt shape: an H1, a blockquote summary, and
  H2 sections of link lists.
"""

from __future__ import annotations

import re
from pathlib import Path

from test_docs import ROOT_OPTIONS, old_names_in, unknown_words

ROOT = Path(__file__).parent.parent
SITE = ROOT / "site"
HOST = "https://fabricsensei.com"

#: The pages of the site: front matter, then Markdown.
PAGES = {
    name: (SITE / name).read_text(encoding="utf-8") for name in ("cli.md", "docs.md")
}
#: Every Markdown file of `site/`, the README included.
MARKDOWN = {
    path.name: path.read_text(encoding="utf-8") for path in sorted(SITE.glob("*.md"))
}
LLMS = (SITE / "llms.txt").read_text(encoding="utf-8")
DISCLAIMER = (SITE / "disclaimer.md").read_text(encoding="utf-8").strip()

#: A row of the table in `site/README.md`: | `/site/path` | `repo/path` |
ROW = re.compile(r"^\| `(?P<path>/[^`]*)` \| `(?P<source>[^`]+)` \|$", re.MULTILINE)
#: A Markdown link or image: [text](target).
LINK = re.compile(r"!?\[[^\]]*\]\((?P<target>[^)\s]+)\)")
#: A bare URL on the site's host.
URL = re.compile(rf"{re.escape(HOST)}(?P<path>/[^\s)`]*)")


def site_map() -> dict[str, str]:
    """Site path → repo path, from the table of `site/README.md`."""
    return {m["path"]: m["source"] for m in ROW.finditer(MARKDOWN["README.md"])}


def slug(heading: str) -> str:
    """The anchor a Markdown renderer makes of a heading."""
    text = re.sub(r"[^\w\s-]", "", heading.strip().lower())
    return re.sub(r"\s+", "-", text)


def broken(target: str, known: dict[str, str]) -> str | None:
    """Why `target` does not resolve, or None. A target is a site path of the
    map, or a URL on the site's host with such a path."""
    if target.startswith(HOST):
        target = target.removeprefix(HOST) or "/"
    if not target.startswith("/"):
        return "not a site path"
    path, _, part = target.partition("#")
    source = known.get(path)
    if source is None:
        return "no row in site/README.md"
    if not (ROOT / source).is_file():
        return f"the source {source} is no file"
    if part:
        text = (ROOT / source).read_text(encoding="utf-8")
        heads = {slug(h) for h in re.findall(r"^#+ (.+)$", text, re.MULTILINE)}
        if part not in heads:
            return f"no heading #{part} in {source}"
    return None


def targets(text: str) -> list[str]:
    """Every link target and every URL on the site's host in `text`."""
    found = [m["target"] for m in LINK.finditer(text)]
    found += [HOST + m["path"] for m in URL.finditer(text)]
    return found


def fs_lines(text: str) -> list[str]:
    """Every `fs` command line of a page: in a code span, or a line of a
    fenced block. An environment prefix (`NAME=value fs`) is dropped."""
    blocks = re.findall(r"```[^\n]*\n(.*?)```", text, re.DOTALL)
    lines = [line.strip() for block in blocks for line in block.splitlines()]
    lines += re.findall(r"`([^`\n]+)`", re.sub(r"```.*?```", "", text, flags=re.DOTALL))
    found = []
    for line in lines:
        line = re.sub(r"^(?:[A-Z_]+=\S+\s+)+", "", line)
        if line == "fs" or line.startswith("fs "):
            found.append(line)
    return found


def not_a_command(line: str) -> list[str]:
    """The words of `line` the typer tree lacks. `fs` alone opens the start
    screen, and options of `fs` itself need no command after them."""
    bad = unknown_words(line)
    if bad == ["<no command>"] and all(w in ROOT_OPTIONS for w in line.split()[1:]):
        return []
    return bad


def front_matter(text: str) -> dict[str, str]:
    found = re.match(r"^---\n(.*?)\n---\n", text, re.DOTALL)
    assert found, "no front matter"
    pairs = (line.split(":", 1) for line in found.group(1).splitlines())
    return {key.strip(): value.strip().strip('"') for key, value in pairs}


# -- the checks are not blind --------------------------------------------


def test_the_checks_see_a_bad_link_and_a_bad_command() -> None:
    known = site_map()
    rows = [
        ("/docs/quickstart", None),
        (f"{HOST}/agents.md", None),
        ("/docs/commands#writes", None),
        ("/docs/commands#nope", "no heading #nope in docs/commands.md"),
        ("/nope", "no row in site/README.md"),
        ("../docs/quickstart.md", "not a site path"),
        (f"{HOST}/nope", "no row in site/README.md"),
    ]
    for target, want in rows:
        assert broken(target, known) == want, target
    for line, want in [
        ("fs", []),
        ("fs --json --agent-info", []),
        ("fs blip acme --nope", ["--nope"]),
        ("fs nope", ["<no command>"]),
    ]:
        assert not_a_command(line) == want, line
    assert fs_lines("`FS_X=1 fs radar`\n```\nfs blip acme\npipx install x\n```") == [
        "fs blip acme",
        "fs radar",
    ]


# -- the rules -----------------------------------------------------------


def test_every_link_resolves_to_a_repo_file_through_the_site_map() -> None:
    known = site_map()
    assert {"/cli", "/docs", "/agents.md", "/llms.txt"} <= set(known)
    for site_path, source in known.items():
        assert (ROOT / source).is_file(), (site_path, source)
    files = {**MARKDOWN, "llms.txt": LLMS}
    for name, text in files.items():
        for target in targets(text):
            assert broken(target, known) is None, (name, target, broken(target, known))
    assert len(targets(PAGES["cli.md"])) >= 6, "the screenshots and the doc links"


def test_each_page_names_its_own_site_path() -> None:
    known = site_map()
    for name, text in PAGES.items():
        meta = front_matter(text)
        assert meta["title"] and meta["description"], name
        assert known[meta["path"]] == f"site/{name}", name
    # The keys of the site's docs collection.
    docs = front_matter(PAGES["docs.md"])
    assert (docs["section"], docs["order"]) == ("Getting started", "0")


def test_every_fs_line_on_a_page_is_a_real_command() -> None:
    for name, text in PAGES.items():
        lines = fs_lines(text)
        assert lines, name
        for line in lines:
            assert not_a_command(line) == [], (name, line)
        assert old_names_in(text) == [], name
    # The names of the menu, each with its command.
    for word in ("Radar", "Blip", "Logs", "Clients", "Connect", "Auth", "Selftest"):
        row = f"| {word} | `fs {word.lower()}` |"
        assert row in PAGES["docs.md"], word


def test_the_disclaimer_ends_both_pages_word_for_word() -> None:
    assert DISCLAIMER == (
        "FabricSensei is not affiliated with or endorsed by Microsoft. "
        "Microsoft Fabric and Power BI are trademarks of Microsoft."
    )
    for name, text in PAGES.items():
        assert text.rstrip().endswith(DISCLAIMER), name


def test_llms_txt_has_the_llms_txt_shape() -> None:
    lines = [line for line in LLMS.splitlines() if line.strip()]
    assert re.fullmatch(r"# \S.*", lines[0]), lines[0]
    assert lines[1].startswith("> ") and len(lines[1]) > 2, lines[1]
    assert sum(line.startswith("# ") for line in lines) == 1
    sections = re.split(r"^## .+$", LLMS, flags=re.MULTILINE)
    assert len(sections) >= 2, "no H2 section"
    entry = re.compile(r"- \[[^\]]+\]\(https://\S+\)(: .+)?")
    for body in sections[1:]:
        items = [line for line in body.splitlines() if line.strip()]
        assert items, "an empty section"
        for line in items:
            assert entry.fullmatch(line), line
    linked = {m["path"] for m in URL.finditer(LLMS)}
    assert {"/agents.md", "/docs/quickstart", "/docs/commands"} <= linked


def test_the_pages_promise_only_a_gated_write() -> None:
    """A write is named with its gate and its typed confirm. No page says
    which tenants take a write, or names an MCP server."""
    for name, text in PAGES.items():
        flat = " ".join(text.split()).lower()
        assert "read-only" in flat and "typed confirm" in flat, name
        for word in ("any tenant", "every tenant", "public write", "mcp"):
            assert word not in flat, (name, word)
