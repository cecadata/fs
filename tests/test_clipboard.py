"""Copy (`c`) on the screens: the system clipboard first, OSC 52 too (#184).

No test runs a real clipboard tool: `shutil.which` and `subprocess.run` are
fakes here, and `conftest.system_clipboard` stands in for the tool everywhere
else.
"""

from __future__ import annotations

import logging
import subprocess
from types import SimpleNamespace

import pytest

from fabricsensei.cli.screens import clipboard

SECRETISH = "https://app.fabric.microsoft.com/groups/aaaaaaaa-0000/x?token=abc"
#: The real tool step, kept before the conftest fake replaces it.
REAL_SYSTEM_COPY = clipboard.system_copy


class Tools:
    """Fake tools on PATH: each name answers with its return code, or raises."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, **answers) -> None:
        self.answers = answers
        self.calls: list[dict] = []
        monkeypatch.setattr(clipboard.shutil, "which", self.which)
        monkeypatch.setattr(clipboard.subprocess, "run", self.run)

    def which(self, name: str) -> str | None:
        return f"/usr/bin/{name}" if name in self.answers else None

    def run(self, argv, **kw):
        self.calls.append({"argv": list(argv), **kw})
        answer = self.answers[argv[0].rsplit("/", 1)[-1]]
        if isinstance(answer, BaseException):
            raise answer
        return SimpleNamespace(returncode=answer)


def test_each_platform_has_its_tools_in_order() -> None:
    assert clipboard.tools("darwin") == [["pbcopy"]]
    assert clipboard.tools("win32") == [["clip"]]
    assert clipboard.tools("linux") == [
        ["wl-copy"],
        ["xclip", "-selection", "clipboard"],
        ["xsel", "-b"],
    ]


def test_the_text_goes_on_stdin_with_no_shell_and_a_timeout(monkeypatch) -> None:
    tools = Tools(monkeypatch, pbcopy=0)
    assert clipboard.copy_with([["pbcopy"]], SECRETISH) is True
    (call,) = tools.calls
    assert call["argv"] == ["/usr/bin/pbcopy"], "the text is never an argument"
    assert call["input"] == SECRETISH.encode()
    assert not call.get("shell")
    assert 0 < call["timeout"] <= 5
    assert call["stdout"] is subprocess.DEVNULL
    assert call["stderr"] is subprocess.DEVNULL


def test_clip_reads_utf16(monkeypatch) -> None:
    tools = Tools(monkeypatch, clip=0)
    assert clipboard.copy_with([["clip"]], "ä") is True
    assert tools.calls[0]["input"] == "ä".encode("utf-16")


def test_a_missing_failing_or_hung_tool_hands_on_to_the_next(monkeypatch) -> None:
    tools = Tools(
        monkeypatch,
        **{
            "xclip": 1,
            "xsel": subprocess.TimeoutExpired("xsel", 2),
        },
    )
    linux = clipboard.tools("linux")
    assert clipboard.copy_with(linux, "x") is False
    # wl-copy is not on PATH, so it never runs.
    assert [c["argv"][0] for c in tools.calls] == ["/usr/bin/xclip", "/usr/bin/xsel"]
    tools.answers["xsel"] = OSError("gone")
    assert clipboard.copy_with(linux, "x") is False
    tools.answers["xsel"] = 0
    assert clipboard.copy_with(linux, "x") is True


class FakeApp:
    def __init__(self, *, driver: bool, boom: bool = False) -> None:
        self._driver = object() if driver else None
        self.boom = boom
        self.sent: list[str] = []

    def copy_to_clipboard(self, text: str) -> None:
        if self.boom:
            raise RuntimeError("no terminal")
        self.sent.append(text)


@pytest.mark.parametrize(
    ("took", "driver", "boom", "outcome"),
    [
        (True, True, False, clipboard.SYSTEM),
        (True, False, False, clipboard.SYSTEM),
        (False, True, False, clipboard.TERMINAL),
        (False, False, False, clipboard.NOTHING),
        (False, True, True, clipboard.NOTHING),
    ],
)
def test_copy_says_what_worked(monkeypatch, took, driver, boom, outcome) -> None:
    monkeypatch.setattr(clipboard, "system_copy", lambda text: took)
    app = FakeApp(driver=driver, boom=boom)
    assert clipboard.copy(app, "text") == outcome
    # OSC 52 is sent whenever a terminal is there, after the tool too.
    assert app.sent == (["text"] if driver and not boom else [])


def test_only_a_tool_that_took_the_text_says_copied() -> None:
    assert clipboard.line(clipboard.SYSTEM, "the link").plain == "› copied the link"
    terminal = clipboard.line(clipboard.TERMINAL, "the link").plain
    assert terminal == "› sent to the terminal clipboard · paste to check"
    assert "copied" not in terminal
    assert clipboard.line(clipboard.NOTHING, "the link").plain == "› could not copy"


def test_no_copied_text_is_logged(monkeypatch, caplog) -> None:
    tools = Tools(monkeypatch, pbcopy=1, **{"wl-copy": 1, "clip": 1})
    monkeypatch.setattr(clipboard, "system_copy", REAL_SYSTEM_COPY)
    caplog.set_level(logging.DEBUG)
    for outcome_app in (FakeApp(driver=True), FakeApp(driver=False)):
        clipboard.copy(outcome_app, SECRETISH)
    assert tools.calls, "the real tool step ran"
    assert SECRETISH not in caplog.text
    assert "token=" not in caplog.text
