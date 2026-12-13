"""Redaction of tenant text — the shapes a secret, a URL or an id can take.

Pure logic (ADR §2): nothing here opens a socket. `fabric.client` cuts the
headers and the failure lines of a call with these shapes, and `core.why` cuts
a failure payload with them before a match result holds it. One set of shapes,
so a shape added for one is added for both.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

#: What a secret value is replaced with.
REDACTED = "<redacted>"
#: What a URL is cut to: no host, no path, no query string survives.
URL_CUT = "[url]"
#: What a full id is cut to.
ID_CUT = "[id]"
#: What an email address is cut to.
EMAIL_CUT = "[email]"
#: What a host name is cut to.
HOST_CUT = "[host]"

#: A header name or a payload key whose value is credential material. Matched
#: by shape, not by an exact list, so a name never seen before is still cut.
SECRET_NAME_RE = re.compile(
    r"^(authorization|proxy-authorization|cookie|set-cookie|sas|sig|"
    r"[\w .-]*(token|key|secret|password|passwd|pwd|credential|"
    r"connection[-_ ]?string|signature)[\w .-]*)$",
    re.IGNORECASE,
)
#: Every URL in a text, in any case, whatever stands in front of it.
URL_RE = re.compile(r"https?://\S*", re.IGNORECASE)
#: A full id anywhere in a text.
ID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
#: A `=` inside a credential (`sr=x&sig=...`) goes on with it; a `=` pad at
#: its end does not take the text after it (`<secret>=)`, `<secret>==/>`).
_PAD = r"=(?=[\w=%+])"
#: A scheme word and its credential, which can stand in quotes.
_BEARER_RE = re.compile(
    r"\b(bearer|basic|negotiate|ntlm|digest)\s+(\\?[\"'])?"
    rf"(?:[A-Za-z0-9._~+/-]|{_PAD})+=*",
    re.IGNORECASE,
)
#: Where a key name starts: not inside a word, but `_` can stand in front
#: (`HTTP_AUTHORIZATION`, the CGI / WSGI key), where `\b` does not fire.
_KEY_START = r"(?<![A-Za-z0-9])"
#: An apostrophe between two word characters, inside a value (`ab'cd`).
_APOSTROPHE = r"(?<=\w)'(?=\w)"
#: One run of a credential: no space, quote, `,` or `;`. A `\` stays in it
#: unless a quote follows (escaped JSON), and so does an apostrophe.
_TOKEN = rf"(?:[^\s\"',;\\]|\\(?![\"'])|{_APOSTROPHE})+"
#: The credential after a known scheme: a run as `_TOKEN`, where a `=` pad
#: ends it (`_PAD`).
_SCHEME_TOKEN = rf"(?:[^\s\"',;\\=]|\\(?![\"'])|{_APOSTROPHE}|{_PAD})+=*"
#: A parameter name in front of a quoted credential (`token="<secret>"`):
#: the quote opens a run of credential characters that a quote closes. A
#: pad and a closing quote (`<secret>=")`) are no parameter name.
_PARAM = r"[\w-]+=(?=\\?[\"'][A-Za-z0-9._~+/-][^\"'\s\\]*\\?[\"'])"
#: The first character of a credential: no space, quote, `,`, `;`, closing
#: bracket or `\`.
_CREDENTIAL_CHAR = r"[^\s\"',;}\]\\]"
#: A second opening quote counts only when a credential follows it, after
#: spaces or not, not a `,`, `;` or a closing bracket (`"", "next"` is an
#: empty value; `'' <secret>` is not).
_TWICE = r"(?=\s*+[^\s,;}\]])"
#: A quoted parameter inside a value (`SSWS token="<secret>="`): a quote
#: right after `=` with a credential behind it opens a run that the value
#: takes whole, so the cut does not end at its opening quote.
_NESTED_DQ = rf"(?<==)\"(?={_CREDENTIAL_CHAR})[^\"\r\n]*\""
_NESTED_SQ = rf"(?<==)'(?={_CREDENTIAL_CHAR})[^'\r\n]*'"
#: The rest of a single-quoted value on its line, apostrophes included.
_SQ_VALUE = rf"(?:{_NESTED_SQ}|[^\r\n']|{_APOSTROPHE})+"
#: The schemes of an `Authorization` header. Only a word from this list is
#: kept as a scheme: an unknown first word is the credential itself.
_AUTH_SCHEMES = (
    r"basic|bearer|digest|dpop|hoba|kerberos|mac|mutual|negotiate|ntlm|"
    r"oauth|pop|token|vapid|scram-sha-1|scram-sha-256|aws4-hmac-sha256|"
    r"sharedkey|sharedkeylite|sharedaccesssignature"
)
#: A value that is wholly `None` or `null` (a dict, a JSON body): no secret,
#: so nothing is cut. `none <secret>` and `null-<secret>` are cut.
_NO_VALUE = r"(?!(?:none|null)\s*+(?:[,}\]\r\n]|$))"
#: An unquoted value: it starts on no quote (an empty `''` stays) and runs
#: to the line end or a double quote, `,`, `}`, `]` and `'` included: a cut
#: that ends early can leave part of the secret.
_UNQUOTED = rf"{_NO_VALUE}(?![\"'])(?:{_NESTED_DQ}|[^\r\n\"\\]|\\(?!\"))+"
#: The key of a header, its closing quote and its separator: `:`, `=`, or
#: `,` after a quoted key (a `('Authorization', '...')` tuple). Each run of
#: spaces is taken once (`*+`): two runs side by side must not backtrack
#: over each other.
_HEAD_SEP = r"(?:\\?[\"']\s*+,|(?:\\?[\"'])?\s*+[:=])\s*+"
#: An `Authorization` header: a known scheme word stays and the credential
#: after it goes, on the same line or the next, in quotes or not, after a
#: parameter name (`Token token="<secret>"`) or not. A header with no known
#: scheme goes whole, to the line end or the quote that closes the
#: value: an unknown scheme word and its credential both go. An unknown
#: word alone at a line end takes the first run of the next line with it
#: (`SSWS\n<secret>`), unless that line starts a header (`Host:`), and so does
#: an unknown word before a quoted credential (`SSWS "<secret>"`). The key and
#: the value can be in double, single or escaped quotes (a JSON body, a
#: Python dict, JSON inside a string), with spaces inside the quote, and the
#: same quote twice in front of a credential (`""<secret>""`). A cut value
#: starts on a character that is not a space. An empty value, `None` and
#: `null` stay.
_AUTH_HEADER_RE = re.compile(
    rf"{_KEY_START}((?:proxy-)?authorization{_HEAD_SEP}"
    rf"(?:(?P<eq>\\\")|(?P<dq>\"(?:\s*+\"{_TWICE})?)"
    rf"|(?P<sq>\\?'(?:\s*+'{_TWICE})?))?\s*+)"
    rf"(?:(?P<scheme>{_AUTH_SCHEMES})\s++"
    rf"(?P<param>{_PARAM})?(?P<cq>(?:\\?[\"']){{0,2}}){_SCHEME_TOKEN}"
    rf"|{_TOKEN}(?P<gap>\s++\\?[\"']|[ \t]*+\r?\n[ \t]*+"
    rf"(?![\w-]+:(?:\s|$))){_TOKEN}"
    r"|(?!\s)(?(eq)(?:[^\r\n\\]|\\(?!\"))+"
    rf"|(?(dq)(?:{_NESTED_DQ}|[^\r\n\"\\]|\\.)+"
    rf"|(?(sq){_SQ_VALUE}|{_UNQUOTED}))))",
    re.IGNORECASE,
)
#: A `Cookie:` or `Set-Cookie:` header, or a `cookie=` pair: the whole value,
#: to the line end or the quote that closes it; a quoted cookie followed by
#: `;` (`'x'; sid=<secret>`) goes to the line end. The key can be in double,
#: single or escaped quotes. An empty value, `None` and `null` stay.
_COOKIE_RE = re.compile(
    rf"{_KEY_START}((?:set-)?cookie(?:\\?[\"'])?\s*+[:=]\s*+"
    rf"(?:(?P<sq>'(?:\s*+'{_TWICE})?)|\\?\"(?:\s*+\"{_TWICE})?)?\s*+)"
    rf"(?(sq){_SQ_VALUE}|{_UNQUOTED})(?:\\?[\"']\s*+;[^\r\n]*)?",
    re.IGNORECASE,
)
#: A JSON web token anywhere: three base64url runs, the first `eyJ`.
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]*")
#: The user part of a URL: `scheme://user:password@host` for any scheme, and
#: a bare `user@` (a token in place of a user) for the web and ftp schemes.
#: `abfss://container@account...` names a container, not a person: it stays.
_USERINFO_RE = re.compile(
    r"\b([a-z][a-z0-9+.-]*://)[^/\s@:\"']+:[^/\s@\"']*@"
    r"|\b((?:https?|ftps?)://)[^/\s@:\"']+@",
    re.IGNORECASE,
)


def _cut_credentials(text: str) -> str:
    """The credential shapes that need no key name: a header, a token, a
    user part. Run before the `key=value` pairs and before a URL cut."""
    text = _DIGEST_RE.sub(lambda m: _DIGEST_PARAM_RE.sub(_cut_value, m.group(0)), text)
    text = _AUTH_HEADER_RE.sub(_cut_header, text)
    # Before the cookie cut: a scheme word that ends a cookie line can have
    # its credential on the next line (`cookie=Bearer\n<secret>`).
    text = _BEARER_RE.sub(lambda m: f"{m.group(1)} {m.group(2) or ''}{REDACTED}", text)
    text = _COOKIE_RE.sub(lambda m: f"{m.group(1)}{REDACTED}", text)
    text = _JWT_RE.sub(REDACTED, text)
    return _USERINFO_RE.sub(lambda m: f"{m.group(1) or m.group(2)}{REDACTED}@", text)


def _cut_header(match: re.Match[str]) -> str:
    """An `Authorization` header with its credential cut. A known scheme word,
    a parameter name and a quote in front of the credential stay; so does a
    line break."""
    head, scheme = match.group(1), match.group("scheme")
    if scheme:
        param, quote = match.group("param") or "", match.group("cq") or ""
        return f"{head}{scheme} {param}{quote}{REDACTED}"
    if match.group("gap") is not None:
        return f"{head}{REDACTED}{match.group('gap')}{REDACTED}"
    return f"{head}{REDACTED}"
#: A value in quotes, whole: spaces and newlines inside it are part of it.
#: Escaped quotes (`\"...\"`, JSON inside a string) count as quotes, and an
#: apostrophe inside a single-quoted value is part of it.
_QUOTED = (
    r"\\\"(?:[^\"\\]|\\(?!\"))*\\\"|\"(?:[^\"\\]|\\.)*\""
    rf"|'(?:[^']|{_APOSTROPHE})*'"
)
#: A value after `=`, as in a connection string: it runs to `;`, `&`, `,` or a
#: quote, spaces and newlines included, and ends on a character that is not
#: a space. A password with a space or a line break in it is cut whole.
_EQUALS_VALUE = rf"[^;&,\"'\s](?:(?:[^;&,\"']|{_APOSTROPHE})*[^;&,\"'\s])?"
#: A value after `:`: one token, as in a header or a log line.
_COLON_VALUE = rf"(?:[^;&\s\"',]|{_APOSTROPHE})+"
#: `Password=...;`, `token: ...`, `"apiKey": "..."` and their kin: a
#: secret-shaped key (a closing quote allowed: double, single or escaped),
#: `=` or `:`, then the value. A quoted value keeps its quotes around
#: `REDACTED`. A key is tried from the start of its run of word characters
#: only: from each letter in it, a long run takes quadratic time.
_PAIR_RE = re.compile(
    r"(?<![\w-])([\w-]*(?:password|passwd|pwd|secret|token|key|sig|sas|signature))"
    rf"(?:((?:\\?[\"'])?\s*=\s*)({_QUOTED}|{_EQUALS_VALUE})"
    rf"|((?:\\?[\"'])?\s*:\s*)({_QUOTED}|{_COLON_VALUE}))",
    re.IGNORECASE,
)
#: A `Digest` credential: the scheme word with its parameter list right
#: after it (`Digest username="..."`, in a header or a log line), to the
#: line end. Only the parameters that carry the proof are cut; `realm`
#: stays. The word `digest` in prose (`digest mismatch, response=403`) has
#: no parameter after it and starts no cut.
_DIGEST_RE = re.compile(r"\bdigest\s++(?=[\w-]+\s*+=)[^\r\n]*", re.IGNORECASE)
_DIGEST_PARAM_RE = re.compile(
    rf"{_KEY_START}(c?nonce|response)(\s*=\s*)({_QUOTED}|{_TOKEN})", re.IGNORECASE
)
#: The values of a plain connection string that name a server, a database or
#: an account: `Data Source=...;Initial Catalog=...;User ID=...`.
_CONNECTION_RE = re.compile(
    r"\b(data source|server|address|initial catalog|database|user id|uid)"
    rf"(\s*=\s*)({_QUOTED}|{_EQUALS_VALUE})",
    re.IGNORECASE,
)


def _cut_value(match: re.Match[str]) -> str:
    """`key<sep><value>` with the value cut. A quoted value keeps its quotes."""
    key = match.group(1)
    groups = [g for g in match.groups()[1:] if g is not None]
    sep, value = groups[0], groups[1]
    quote = value[:2] if value[:2] == '\\"' else ""
    quote = quote or (value[0] if value[:1] in ("'", '"') else "")
    return f"{key}{sep}{quote}{REDACTED}{quote}"
#: An email address, tried from the start of its run only (as `_PAIR_RE`).
_EMAIL_RE = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
#: A host name candidate: labels with a dot and a letter-only last label, in
#: any case. `_host` decides whether it is one.
_HOST_RE = re.compile(
    r"\b(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}\b", re.IGNORECASE
)
#: Last labels that make a mixed-case name a host (`Sql01.Contoso.com`).
_HOST_ENDS = frozenset(
    {"com", "net", "org", "io", "gov", "edu", "int", "local", "lan", "internal",
     "corp", "cloud", "azure", "windows", "example", "invalid", "test",
     "localhost"}
)  # fmt: skip


def _host(match: re.Match[str]) -> str:
    """A host in one case (`sql01.example`, `SQL01.EXAMPLE`), or one that ends
    in a known last label. A mixed-case dotted name of M or of code
    (`Web.Contents`, `Table.SelectRows`) is no host and stays."""
    name = match.group(0)
    last = name.rsplit(".", 1)[1].lower()
    if name.islower() or name.isupper() or last in _HOST_ENDS:
        return HOST_CUT
    return name
#: How deep `redact_payload` walks. Deeper values are cut whole.
_MAX_DEPTH = 8


def cut_urls(text: str) -> str:
    """Every URL in `text` cut to `URL_CUT`."""
    return URL_RE.sub(URL_CUT, text)


def cut_ids(text: str) -> str:
    """Every full id in `text` cut to `ID_CUT`."""
    return ID_RE.sub(ID_CUT, text)


def cut_secrets(text: str) -> str:
    """A text with every secret cut: a bearer or basic credential, and the
    value of a `Password=`, `key=`, `token=` pair and its kin. Hosts, URLs
    without a secret pair, and emails stay: for a value a person must see,
    like a server name in a model parameter (#150)."""
    text = _cut_credentials(text)
    return _PAIR_RE.sub(_cut_value, text)


def redact_text(text: str) -> str:
    """A text with every secret, URL, email and host cut. Ids stay.

    Order matters: a URL holds a host and can hold a `sig=`, so it is cut
    whole first, before a `=` value that runs to the next `;` could take the
    text after it. An email holds a host, so it goes before the host.
    """
    text = _cut_credentials(text)
    text = cut_urls(text)
    text = _PAIR_RE.sub(_cut_value, text)
    text = _CONNECTION_RE.sub(_cut_value, text)
    text = _EMAIL_RE.sub(EMAIL_CUT, text)
    return _HOST_RE.sub(_host, text)


def redact_payload(value: Any, depth: int = 0) -> Any:
    """A failure payload with every secret cut, in the same shape.

    The value of a secret-shaped key is `REDACTED`. Every other string goes
    through `redact_text`, and a string that holds JSON is decoded, cut, and
    written back as JSON. Anything that is not a mapping, a list or a string
    is kept.
    """
    if depth > _MAX_DEPTH:
        return REDACTED
    if isinstance(value, Mapping):
        return {
            key: (
                REDACTED
                if SECRET_NAME_RE.match(str(key))
                else redact_payload(inner, depth + 1)
            )
            for key, inner in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_payload(inner, depth + 1) for inner in value]
    if isinstance(value, bytes):
        return redact_payload(value.decode("utf-8", "replace"), depth)
    if isinstance(value, str):
        stripped = value.strip()
        if stripped[:1] in ("{", "["):
            try:
                inner = json.loads(stripped)
            except ValueError:
                return redact_text(value)
            return json.dumps(
                redact_payload(inner, depth + 1), ensure_ascii=False, default=str
            )
        return redact_text(value)
    return value
