"""Secret / PII scanner and masker (design spec section 7, rules 4 and 5).

The pipeline runs ``scan`` on every WHOLE turn before chunking (so a secret
cannot straddle a chunk boundary), then ``mask``s the flagged spans before any
text reaches an LLM or the database.

Design rules:
* Standard library only.
* Every pattern is linear-time: each repetition is either bounded or anchored
  by a mandatory literal separator, and each pattern that can start inside a
  long run is guarded by a negative lookbehind so it only starts at a token
  boundary. Private-key blocks are found procedurally (BEGIN/END index + bisect)
  instead of with an unbounded lazy ``.*?``.
* ``scan`` never raises on a ``str`` (it is deliberately not wrapped in a
  catch-all: a failure must stop ingestion, not silently return "clean").
* ``[REDACTED:<kind>]`` markers are never re-flagged: candidate spans are clipped
  around existing markers, and keyword heuristics ignore keywords inside them.
* Overlapping or touching candidates are merged into one span (their union).
  The kind is chosen by ``_PRIORITY``. Generic/heuristic ``api_key`` matches
  (key=value assignments, the entropy heuristic) are *fallbacks*: when they
  overlap a match from a specific detector, the specific kind wins.
"""
from __future__ import annotations

import bisect
import math
import re
from collections import Counter
from dataclasses import dataclass

FLAG_KINDS = ("api_key", "private_key", "password", "bearer_token", "cloud_key",
              "email", "phone", "internal_host", "local_path")

# Most specific first. Used to pick the kind of a merged span.
_PRIORITY = ("private_key", "cloud_key", "api_key", "bearer_token", "password",
             "email", "phone", "internal_host", "local_path")
_RANK = {k: i for i, k in enumerate(_PRIORITY)}
_FALLBACK_OFFSET = len(_PRIORITY)

# Shannon-entropy threshold (bits/char) for the keyword-proximity heuristic.
# Random base62 tokens of length 24..40 score ~4.2..5.0; camelCase identifiers
# and English-ish strings of the same length score ~3.3..3.9.
ENTROPY_THRESHOLD = 4.0
_MIN_HEURISTIC_LEN = 24
_HEURISTIC_WINDOW = 256  # chars after the keyword, same line only


@dataclass(frozen=True)
class Flag:
    kind: str
    start: int
    end: int


_A = re.ASCII
_MARKER = re.compile(r"\[REDACTED:[a-z_]{1,32}\]", _A)

# ---------------------------------------------------------------- private_key
# Header/footer of any PEM/PGP private key ("RSA", "EC", "OPENSSH",
# "ENCRYPTED", "PGP ... BLOCK"). Body found procedurally (see _private_keys).
_PK_BEGIN = re.compile(r"-----BEGIN (?:[A-Z0-9]{1,16} ){0,3}PRIVATE KEY(?: BLOCK)?-----", _A)
_PK_END = re.compile(r"-----END (?:[A-Z0-9]{1,16} ){0,3}PRIVATE KEY(?: BLOCK)?-----", _A)
_PK_MAX_BODY = 16384
# Fallback when no END is near: base64 runs separated by real or JSON-escaped
# newlines/whitespace. Each repetition starts with a mandatory separator.
_PK_BODY = re.compile(r"(?:(?:\s|\\n|\\r)+[A-Za-z0-9+/=:\-,]{8,})*", _A)

# ------------------------------------------------------------------ cloud_key
_CLOUD = [
    # AWS access key ids: fixed 4-char prefix + 16 upper/digits.
    re.compile(r"(?<![A-Z0-9])(?:AKIA|ASIA|AGPA|AIDA|AROA|AIPA|ANPA|ANVA|ABIA|ACCA)"
               r"[A-Z0-9]{16}(?![A-Z0-9])", _A),
    # Google API key: "AIza" + 35 url-safe chars.
    re.compile(r"(?<![A-Za-z0-9_\-])AIza[0-9A-Za-z_\-]{35}(?![A-Za-z0-9_\-])", _A),
]
_CLOUD_VALUE = [
    # AWS secret access key assigned to its well-known name: 40 base64 chars.
    re.compile(r"(?i)(?<![a-z0-9])aws_?secret_?(?:access_?)?key[\"']?\s*(?::=|=>|[:=])"
               r"\s*[\"']?([A-Za-z0-9/+=]{40})(?![A-Za-z0-9/+=])", _A),
    # Azure storage / service-bus connection string keys.
    re.compile(r"(?i)(?:AccountKey|SharedAccessKey)=([A-Za-z0-9+/]{20,}={0,2})", _A),
    # GCP service-account JSON private_key_id (40 hex).
    re.compile(r"\"private_key_id\"\s*:\s*\"([0-9a-f]{40})\"", _A),
]

# -------------------------------------------------------------------- api_key
# Vendor tokens with a recognisable prefix (Anthropic/OpenAI "sk-", GitHub,
# GitLab, Slack, Stripe secret/restricted, npm, Hugging Face, SendGrid, Slack
# webhooks).
_API_PREFIXED = re.compile(
    r"(?<![A-Za-z0-9_\-])(?:"
    r"sk-[A-Za-z0-9_\-]{20,}"
    r"|gh[pousr]_[A-Za-z0-9]{30,}"
    r"|github_pat_[A-Za-z0-9_]{40,}"
    r"|glpat-[A-Za-z0-9_\-]{20,}"
    r"|xox[abposr]-[A-Za-z0-9\-]{10,}"
    r"|(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}"
    r"|npm_[A-Za-z0-9]{36}"
    r"|hf_[A-Za-z0-9]{30,}"
    r"|SG\.[A-Za-z0-9_\-]{16,}\.[A-Za-z0-9_\-]{16,}"
    r")|https://hooks\.slack\.com/services/[A-Za-z0-9/]{20,}", _A)
# Fallback: key-ish name, assignment, value. Value validated by _secretish.
def _name(snake: str, camel: str, caps: str) -> str:
    """Key-name alternation that recognises a keyword as a name component in
    three spellings, without matching words that merely contain it:
    * snake/plain, any case, not preceded by a letter: ``api_key``,
      ``DB_PASSWORD``, ``"SessionToken"``, ``apiKey``;
    * camelCase/PascalCase component: the Capitalised keyword right after a
      letter or digit: ``githubToken``, ``stripeSecretKey``, ``DBPassword``;
    * run-together ALL-CAPS: the upper-case keyword right after an upper-case
      letter or digit: ``PGPASSWORD``, ``GITHUBTOKEN``.
    Lower-case run-togethers (``tokenizer``, ``monkeypatch``) never match.
    """
    return (rf"(?:(?<![A-Za-z])(?i:{snake})|(?<=[A-Za-z0-9])(?:{camel})"
            rf"|(?<=[A-Z0-9])(?:{caps}))")


# Fallback: key-ish name, assignment, value. Value validated by _secretish.
_API_ASSIGN = re.compile(
    _name(r"x-api-key|api_?key|apikey|access_?key(?:_?id)?|secret_?(?:access_?)?key"
          r"|client_?secret|(?:auth|access|refresh|api|session|private|bot)_?token"
          r"|secret|token",
          r"A(?:pi|PI)Key|AccessKey(?:Id)?|Secret(?:Access)?Key|ClientSecret"
          r"|(?:Auth|Access|Refresh|Api|API|Session|Private|Bot)?Token|Secret",
          r"APIKEY|ACCESSKEY|SECRETKEY|SECRET|TOKEN")
    + r"(?![A-Za-z0-9])[\"']?\s*(?::=|=>|[:=])\s*[\"']?"
    r"([A-Za-z0-9_\-+/=.~]{12,512})", _A)
# Fallback heuristic: keyword, then a long high-entropy token later on the
# same line (see _entropy_tokens).
_KEYWORD = re.compile(
    _name(r"keys?|tokens?|secrets?|passwd|password|credentials?|apikey",
          r"Keys?|Tokens?|Secrets?|Passwd|Password|Credentials?",
          r"KEYS?|TOKENS?|SECRETS?|PASSWD|PASSWORD|CREDENTIALS?")
    + r"(?![A-Za-z])", _A)
_TOKEN = re.compile(r"(?<![A-Za-z0-9+/_\-=])[A-Za-z0-9+/_\-=]{24,}", _A)
_HEX = re.compile(r"[0-9a-fA-F\-]+", _A)

# --------------------------------------------------------------- bearer_token
_BEARER = [
    # "Bearer <token>" anywhere (headers, curl -H, prose with a real value).
    re.compile(r"(?i)(?<![a-z])bearer\s+([A-Za-z0-9\-._~+/]{8,}=*)", _A),
    # "Authorization: <scheme> <value>" (Basic, Token, Bot, ...).
    re.compile(r"(?i)(?<![a-z])authorization[\"']?\s*[:=]\s*[\"']?"
               r"(?:(?:bearer|basic|token|bot|digest|negotiate)\s+)?"
               r"([A-Za-z0-9\-._~+/]{8,}=*)", _A),
]
# JSON Web Tokens: three base64url segments, the first starting with "eyJ".
_JWT = re.compile(r"(?<![A-Za-z0-9_\-])eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"
                  r"\.[A-Za-z0-9_\-]{10,}", _A)

# ------------------------------------------------------------------- password
# password/passwd/passphrase/pwd/pass (snake, camelCase or run-together caps,
# e.g. DB_PASS, dbPassword, PGPASSWORD) followed by an assignment and a value.
# Quoted values are taken as-is; unquoted values are validated (_password_ok).
_PASSWORD = re.compile(
    _name(r"password|passwd|passphrase|pwd|pass",
          r"Password|Passwd|Passphrase",
          r"PASSWORD|PASSWD|PASSPHRASE")
    + r"(?![A-Za-z0-9])[\"']?\s*(?P<sep>:=|=>|[:=])\s*"
    r"(?:\"(?P<dq>[^\"\r\n]{1,256})\"|'(?P<sq>[^'\r\n]{1,256})'"
    r"|(?P<bare>[^\s\"',;)}\[\]]{1,256}))", _A)
# CLI flag with a space: --password hunter2
_PASSWORD_CLI = re.compile(r"(?i)(?<![a-z0-9\-])--(?:password|passwd|pass)\s+"
                           r"([^\s\"'\-][^\s\"']{0,255})", _A)
# Credentials embedded in a URL: scheme://user:PASSWORD@host
_URL_CRED = re.compile(r"(?i)(?<![a-z0-9+.\-])[a-z][a-z0-9+.\-]{1,20}://"
                       r"[^\s:/@\"'<>]{1,128}:([^\s/@\"'<>]{1,256})@", _A)

# ---------------------------------------------------------------------- email
# Local part may not start mid-token; domain is labels + an alphabetic TLD.
_EMAIL = re.compile(r"(?<![A-Za-z0-9._%+\-])([A-Za-z0-9._%+\-]{1,64})@"
                    r"(?:[A-Za-z0-9\-]{1,63}\.){1,8}[A-Za-z]{2,24}(?![A-Za-z0-9\-])", _A)
_EMAIL_IGNORE_LOCAL = {"git", "noreply", "no-reply"}

# ---------------------------------------------------------------------- phone
_PHONE = [
    # International with separators: +CC then 2..5 groups ("+1 415 555 0100").
    re.compile(r"(?<![A-Za-z0-9+])\+[0-9]{1,3}(?:[ .\-]\(?[0-9]{1,4}\)?){2,5}(?![A-Za-z0-9])", _A),
    # International compact E.164: +14155550100
    re.compile(r"(?<![A-Za-z0-9+])\+[0-9]{10,15}(?![A-Za-z0-9])", _A),
    # North-American: (415) 555-0100, 415-555-0100, 415.555.0100 (consistent sep).
    re.compile(r"(?<![A-Za-z0-9.\-])(?:\([0-9]{3}\)\s?[0-9]{3}[\-.\s][0-9]{4}"
               r"|[0-9]{3}([\-.])[0-9]{3}\1[0-9]{4})(?![A-Za-z0-9]|[.\-][0-9])", _A),
]

# -------------------------------------------------------------- internal_host
_OCTET = r"(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])"
# RFC1918 IPv4 only (10/8, 172.16/12, 192.168/16). Loopback is not flagged.
_PRIVATE_IP = re.compile(
    r"(?<![0-9.])(?:10(?:\." + _OCTET + r"){3}|172\.(?:1[6-9]|2[0-9]|3[01])(?:\." + _OCTET
    + r"){2}|192\.168(?:\." + _OCTET + r"){2})(?![0-9]|\.[0-9])", _A)
# Hostnames under internal-only suffixes. Validated by _host_ok.
_INTERNAL_HOST = re.compile(
    r"(?i)(?<![A-Za-z0-9.\-_])((?:[a-z0-9\-]{1,63}\.){1,10})"
    r"(internal|corp|local|lan|intranet|localdomain|home\.arpa)(?!\.?[A-Za-z0-9_\-])", _A)
_HOST_FIRST_LABEL_DENY = {
    "self", "this", "cls", "super", "settings", "config", "os", "obj", "ctx",
    "module", "app", "window", "document", "req", "request", "res", "response",
    "args", "kwargs", "opts", "options", "env", "props", "state", "threading",
    "com", "org", "net", "io", "java", "javax", "android", "androidx", "kotlin", "scala",
}

# ----------------------------------------------------------------- local_path
_PATH_TAIL = r"[^\s\"'<>|*?`\[\]\\/]+[^\s\"'<>|*?`\[\]]*"
# Windows user-profile paths, any slash style (incl. JSON-escaped "\\").
_WIN_PATH = re.compile(r"(?i)(?<![A-Za-z0-9])[A-Za-z]:[\\/]{1,2}"
                       r"(?:users|documents and settings)[\\/]{1,2}" + _PATH_TAIL, _A)
# POSIX home directories, plus git-bash (/c/Users) and WSL (/mnt/c/Users).
_POSIX_PATH = re.compile(r"(?<![A-Za-z0-9_.\-/~])(?:/mnt/[A-Za-z]|/[A-Za-z])?"
                         r"/(?:home|Users)/" + _PATH_TAIL, _A)
_PATH_TRAILING = ".,;:!?)}'\""

_PLACEHOLDER_START = tuple("$<{%*[=(")
_PLACEHOLDER_VALUES = {"none", "null", "nil", "true", "false", "undefined", "xxx",
                       "changeme", "redacted", "..."}
_PASSWORD_WORDS = {"password", "passwd", "passphrase", "pwd", "pass", "secret"}
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*", _A)
_DOTTED_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+", _A)


# ---------------------------------------------------------------- validators
def _classes(s: str) -> int:
    return (any(c.islower() for c in s) + any(c.isupper() for c in s)
            + any(c.isdigit() for c in s))


def _entropy(s: str) -> float:
    n = len(s)
    return -sum((c / n) * math.log2(c / n) for c in Counter(s).values()) if n else 0.0


def _placeholder(v: str) -> bool:
    return (not v or v.startswith(_PLACEHOLDER_START) or v.lower() in _PLACEHOLDER_VALUES
            or set(v) <= {"*", "x", "X", "."})


def _secretish(v: str) -> bool:
    """Value of a key=value assignment that looks like a credential."""
    v = v.rstrip(".")
    if len(v) < 12 or _placeholder(v) or _DOTTED_IDENT.fullmatch(v):
        return False
    if _HEX.fullmatch(v) and len(v.replace("-", "")) >= 16:
        return True  # hex/uuid values assigned to a key name are secrets
    return _classes(v) >= 2


def _token_ok(v: str) -> bool:
    """Bearer/Authorization value: reject plain words like 'tokens'."""
    if re.fullmatch(r"[A-Za-z\-]+", v):
        return len(v) >= 20 and _classes(v) >= 2
    return True


def _password_ok(m: re.Match, text: str) -> bool:
    if m.group("dq") is not None or m.group("sq") is not None:
        return not _placeholder(m.group("dq") or m.group("sq"))
    v = m.group("bare")
    low = v.lower()
    if len(v) < 3 or _placeholder(v) or _DOTTED_IDENT.fullmatch(v):
        return False
    if low in _PASSWORD_WORDS:
        return False  # password=password (kwarg passing)
    if (_IDENT.fullmatch(v) and not any(c.isdigit() for c in v)
            and ("_" in v or any(w in low for w in ("pass", "pwd", "secret")))):
        return False  # variable names: get_password, password_field, new_password
    # Anything carrying digits/symbols (secret123, Passw0rd!x) is a value.
    head = v.split("(", 1)[0]
    if "(" in v and (_IDENT.fullmatch(head) or _DOTTED_IDENT.fullmatch(head)):
        return False  # function call: get_password(), os.getenv("X")
    if m.group("sep") == ":" and v.isalpha():
        return False  # "Password: enter it ..." / "password: str"
    return True


def _heuristic_ok(v: str) -> bool:
    if _HEX.fullmatch(v):
        return False  # git SHAs, digests, UUIDs: hashes in prose are not secrets
    has_digit = any(c.isdigit() for c in v)
    has_alpha = any(c.isalpha() for c in v)
    return has_digit and has_alpha and _classes(v) >= 2 and _entropy(v) >= ENTROPY_THRESHOLD


def _host_ok(m: re.Match, text: str) -> bool:
    labels = m.group(1).rstrip(".").split(".")
    if labels[0].lower() in _HOST_FIRST_LABEL_DENY:
        return False
    if len(labels) >= 2 or m.group(2).lower() != "local":
        return True
    # single label under ".local": only with URL / user@ / port context
    before = text[max(0, m.start() - 3):m.start()]
    after = text[m.end():m.end() + 2]
    return before.endswith(("://", "@")) or bool(re.match(r":[0-9]", after))


# ------------------------------------------------------------------ scanning
def _private_keys(text: str) -> list[tuple[int, int]]:
    ends = [(m.start(), m.end()) for m in _PK_END.finditer(text)]
    end_starts = [s for s, _ in ends]
    spans: list[tuple[int, int]] = []
    covered = 0
    for b in _PK_BEGIN.finditer(text):
        if b.start() < covered:
            continue
        i = bisect.bisect_left(end_starts, b.end())
        if i < len(ends) and ends[i][0] - b.end() <= _PK_MAX_BODY:
            end = ends[i][1]
        else:  # truncated key: header plus base64-looking body lines
            end = _PK_BODY.match(text, b.end()).end()
        spans.append((b.start(), end))
        covered = end
    return spans


def _entropy_tokens(text: str, markers: list[tuple[int, int]]) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    scanned = 0
    for kw in _KEYWORD.finditer(text):
        if _inside(kw.start(), markers):
            continue
        lo = max(kw.end(), scanned)
        hi = kw.end() + _HEURISTIC_WINDOW
        nl = text.find("\n", kw.end(), hi)
        if nl != -1:
            hi = nl
        if lo >= hi:
            continue
        for t in _TOKEN.finditer(text, lo, hi):
            if _heuristic_ok(t.group()):
                spans.append((t.start(), t.end()))
        scanned = hi
    return spans


def _inside(pos: int, markers: list[tuple[int, int]]) -> bool:
    i = bisect.bisect_right(markers, (pos, float("inf"))) - 1
    return i >= 0 and markers[i][0] <= pos < markers[i][1]


def _candidates(text: str, markers: list[tuple[int, int]]) -> list[tuple[int, int, int]]:
    """(start, end, rank) candidates; lower rank wins on merge."""
    out: list[tuple[int, int, int]] = []

    def add(s: int, e: int, kind: str, fallback: bool = False) -> None:
        if s < e:
            out.append((s, e, _RANK[kind] + (_FALLBACK_OFFSET if fallback else 0)))

    for s, e in _private_keys(text):
        add(s, e, "private_key")
    for p in _CLOUD:
        for m in p.finditer(text):
            add(m.start(), m.end(), "cloud_key")
    for p in _CLOUD_VALUE:
        for m in p.finditer(text):
            add(m.start(1), m.end(1), "cloud_key")
    for m in _API_PREFIXED.finditer(text):
        v = m.group()
        if v.startswith("sk-") and re.fullmatch(r"sk-[a-z\-]+", v):
            continue  # kebab-case words, not a key
        add(m.start(), m.end(), "api_key")
    for m in _API_ASSIGN.finditer(text):
        v = m.group(1).rstrip(".")
        if _secretish(v):
            add(m.start(1), m.start(1) + len(v), "api_key", fallback=True)
    for s, e in _entropy_tokens(text, markers):
        add(s, e, "api_key", fallback=True)
    for p in _BEARER:
        for m in p.finditer(text):
            if _token_ok(m.group(1)):
                add(m.start(1), m.end(1), "bearer_token")
    for m in _JWT.finditer(text):
        add(m.start(), m.end(), "bearer_token")
    for m in _PASSWORD.finditer(text):
        if _password_ok(m, text):
            g = m.lastgroup
            add(m.start(g), m.end(g), "password")
    for p in (_PASSWORD_CLI, _URL_CRED):
        for m in p.finditer(text):
            if not _placeholder(m.group(1)):
                add(m.start(1), m.end(1), "password")
    for m in _EMAIL.finditer(text):
        if m.group(1).lower() not in _EMAIL_IGNORE_LOCAL:
            add(m.start(), m.end(), "email")
    for i, p in enumerate(_PHONE):
        for m in p.finditer(text):
            if i == 0 and not 8 <= sum(c.isdigit() for c in m.group()) <= 15:
                continue
            add(m.start(), m.end(), "phone")
    for m in _PRIVATE_IP.finditer(text):
        add(m.start(), m.end(), "internal_host")
    for m in _INTERNAL_HOST.finditer(text):
        if _host_ok(m, text):
            add(m.start(), m.end(), "internal_host")
    for p in (_WIN_PATH, _POSIX_PATH):
        for m in p.finditer(text):
            v = m.group().rstrip(_PATH_TRAILING)
            add(m.start(), m.start() + len(v), "local_path")
    return out


def _clip(cands: list[tuple[int, int, int]], markers: list[tuple[int, int]]):
    """Remove marker spans from candidates (a span may split in two)."""
    if not markers:
        return cands
    out = []
    starts = [s for s, _ in markers]
    for s, e, r in cands:
        i = max(0, bisect.bisect_right(starts, s) - 1)
        cur = s
        while i < len(markers) and markers[i][0] < e:
            ms, me = markers[i]
            if me > cur:
                if ms > cur:
                    out.append((cur, ms, r))
                cur = max(cur, me)
            i += 1
        if cur < e:
            out.append((cur, e, r))
    return out


def _merge(cands: list[tuple[int, int, int]]) -> list[Flag]:
    """Union overlapping/touching spans; the lowest rank names the kind."""
    flags: list[Flag] = []
    cur_s = cur_e = cur_r = None
    for s, e, r in sorted(cands):
        if cur_s is not None and s <= cur_e:
            cur_e = max(cur_e, e)
            cur_r = min(cur_r, r)
            continue
        if cur_s is not None:
            flags.append(Flag(_PRIORITY[cur_r % _FALLBACK_OFFSET], cur_s, cur_e))
        cur_s, cur_e, cur_r = s, e, r
    if cur_s is not None:
        flags.append(Flag(_PRIORITY[cur_r % _FALLBACK_OFFSET], cur_s, cur_e))
    return flags


def scan(text: str) -> list[Flag]:
    """Return sorted, non-overlapping flags for every secret/PII span in ``text``."""
    markers = [(m.start(), m.end()) for m in _MARKER.finditer(text)]
    return _merge(_clip(_candidates(text, markers), markers))


def mask(text: str, flags: list[Flag]) -> str:
    """Replace each flagged span with ``[REDACTED:<kind>]``.

    Flags are clamped to the text, empty ones ignored, and overlapping or
    touching ones merged (kind by priority), so any flag list is safe.
    """
    n = len(text)
    cands = []
    for f in flags:
        s, e = max(0, f.start), min(n, f.end)
        if s < e:
            cands.append((s, e, _RANK.get(f.kind, _FALLBACK_OFFSET - 1)))
    out: list[str] = []
    pos = 0
    for f in _merge(cands):
        out.append(text[pos:f.start])
        out.append(f"[REDACTED:{f.kind}]")
        pos = f.end
    out.append(text[pos:])
    return "".join(out)


def mask_is_clean(text: str) -> bool:
    """True when ``scan(text)`` finds nothing."""
    return not scan(text)
