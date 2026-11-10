"""Tests for the secret/PII scanner.

Every planted secret below is an obviously fake string assembled in this file.
"""
import time

import pytest

from acki_kg.scanner import FLAG_KINDS, Flag, mask, mask_is_clean, scan

# ---- fake secrets (built by concatenation, never real) -------------------
ANT_KEY = "sk-ant-api03-" + "A" * 40
OPENAI_KEY = "sk-proj-" + "Ab1" * 12
GH_TOKEN = "ghp_" + "Z9" * 18
SLACK_TOKEN = "xoxb-" + "1234567890-" + "abcDEF" * 3
GOOGLE_KEY = "AIza" + "Sy" + "B" * 33
AWS_ID = "AKIA" + "ABCDEFGHIJKLMNOP"
AWS_SECRET = "wJalrXUtnFEMI/" + "K7MDENG/" + "bPxRfiCY" + "EXAMPLEKEY"  # 40 chars
JWT = "eyJ" + "hbGciOiJIUzI1NiJ9" + ".eyJ" + "zdWIiOiIxMjM0NTY3ODkwIn0" + "." + "SflKxwRJSMeKKF2QT4fwpM"
PK_BODY_1 = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC" + "FAKEFAKEFAKE"
PK_BODY_2 = "BKcwggSjAgEAAoIBAQC7" + "FAKEFAKEFAKEFAKE"
PRIVATE_KEY = (
    "-----BEGIN PRIVATE KEY-----\n"
    + PK_BODY_1 + "\n"
    + PK_BODY_2 + "\n"
    + "-----END PRIVATE KEY-----"
)
ENTROPY_TOKEN = "q7Xk2Lm9Pz4Rt8Wv3Ny6Bc1Hd5Jf0Gs"  # 32 chars, mixed classes

GIT_SHA = "3f2a9c1e8b7d6a5f4e3d2c1b0a9f8e7d6c5b4a39"
UUID = "550e8400-e29b-41d4-a716-446655440000"


def covering(flags, text, secret, kind):
    i = text.index(secret)
    return [f for f in flags
            if f.kind == kind and f.start <= i and f.end >= i + len(secret)]


@pytest.mark.parametrize("text,secret,kind", [
    (f"use key {ANT_KEY} here", ANT_KEY, "api_key"),
    (f"key:\n{PRIVATE_KEY}\ndone", PK_BODY_1, "private_key"),
    ("db settings password=hunter2 ok", "hunter2", "password"),
    ("Authorization: Bearer abc.def.ghi", "abc.def.ghi", "bearer_token"),
    (f"id {AWS_ID} end", AWS_ID, "cloud_key"),
    ("mail a@b.com now", "a@b.com", "email"),
    ("call +1 415 555 0100 tomorrow", "+1 415 555 0100", "phone"),
    ("ssh to 10.0.0.5 then", "10.0.0.5", "internal_host"),
    ("connect to db.corp.internal:5432", "db.corp.internal", "internal_host"),
    (r"open C:\Users\alice\x now", r"C:\Users\alice\x", "local_path"),
    ("open /home/alice/x now", "/home/alice/x", "local_path"),
])
def test_detects_each_kind(text, secret, kind):
    assert kind in FLAG_KINDS
    assert covering(scan(text), text, secret, kind), scan(text)


@pytest.mark.parametrize("text,secret,kind", [
    (f"OPENAI_API_KEY={OPENAI_KEY}", OPENAI_KEY, "api_key"),
    (f"export GITHUB_TOKEN={GH_TOKEN}", GH_TOKEN, "api_key"),
    (f"slack {SLACK_TOKEN}", SLACK_TOKEN, "api_key"),
    (f"maps key {GOOGLE_KEY}", GOOGLE_KEY, "cloud_key"),
    (f"aws_secret_access_key = {AWS_SECRET}", AWS_SECRET, "cloud_key"),
    ("DefaultEndpointsProtocol=https;AccountKey=" + "Zm9v" * 10 + "==;",
     "Zm9v" * 10 + "==", "cloud_key"),
    (f"token {JWT}", JWT, "bearer_token"),
    ('{"password": "s3cr3t pass"}', "s3cr3t pass", "password"),
    ("DB_PASSWORD: hunter2", "hunter2", "password"),
    ("mysql --password hunter2 -u root", "hunter2", "password"),
    ("postgres://admin:hunter2@db:5432/app", "hunter2", "password"),
    (f"the secret is {ENTROPY_TOKEN} for prod", ENTROPY_TOKEN, "api_key"),
    (f'api_key = "{ENTROPY_TOKEN}"', ENTROPY_TOKEN, "api_key"),
    ("-----BEGIN RSA PRIVATE KEY-----\n" + PK_BODY_1 + "\n-----END RSA PRIVATE KEY-----",
     PK_BODY_1, "private_key"),
    ("-----BEGIN OPENSSH PRIVATE KEY-----\n" + PK_BODY_2 + "\n-----END OPENSSH PRIVATE KEY-----",
     PK_BODY_2, "private_key"),
    ("reach me at jane.doe@example.com.", "jane.doe@example.com", "email"),
    ("office (415) 555-0100", "(415) 555-0100", "phone"),
    ("gw 172.20.1.1:80", "172.20.1.1", "internal_host"),
    ("router 192.168.1.10", "192.168.1.10", "internal_host"),
    ("see https://wiki.lan/page", "wiki.lan", "internal_host"),
    ("open /Users/alice/proj/a.py", "/Users/alice/proj/a.py", "local_path"),
    ("open C:/Users/alice/proj", "C:/Users/alice/proj", "local_path"),
    ("open /mnt/c/Users/alice/proj", "/mnt/c/Users/alice/proj", "local_path"),
])
def test_detects_more_variants(text, secret, kind):
    assert covering(scan(text), text, secret, kind), scan(text)


ALL_SECRETS_TEXT = "\n".join([
    f"Here is my key {ANT_KEY} and github {GH_TOKEN}.",
    f"> quoted: \"the token is {OPENAI_KEY}\"",
    PRIVATE_KEY,
    "password=hunter2",
    "Authorization: Bearer abc.def.ghi",
    f"aws {AWS_ID}",
    "Contact a@b.com or +1 415 555 0100.",
    "Hosts: 10.0.0.5 and db.corp.internal:5432",
    r"Paths: C:\Users\alice\x and /home/alice/x",
])
ALL_SECRETS = [ANT_KEY, GH_TOKEN, OPENAI_KEY, PK_BODY_1, PK_BODY_2, "hunter2",
               "abc.def.ghi", AWS_ID, "a@b.com", "+1 415 555 0100", "10.0.0.5",
               "db.corp.internal", "alice"]


def test_mask_replaces_and_is_idempotent():
    t = ALL_SECRETS_TEXT
    f = scan(t)
    m = mask(t, f)
    assert "[REDACTED:api_key]" in m
    assert "[REDACTED:private_key]" in m
    assert scan(m) == []
    assert mask_is_clean(m)
    assert mask(m, scan(m)) == m
    assert not mask_is_clean(t)


def test_masked_text_contains_no_secret():
    m = mask(ALL_SECRETS_TEXT, scan(ALL_SECRETS_TEXT))
    for s in ALL_SECRETS:
        assert s not in m, s


def test_secret_in_quote_masked_same_way():
    plain = f"key {ANT_KEY}"
    quoted = f'> "key {ANT_KEY}"'
    md_quote = f"> user said: `{ANT_KEY}`"
    for t in (plain, quoted, md_quote):
        m = mask(t, scan(t))
        assert ANT_KEY not in m
        assert "[REDACTED:api_key]" in m


def test_markers_are_not_reflagged():
    t = ("[REDACTED:local_path] [REDACTED:api_key] then key [REDACTED:password] "
         "[REDACTED:email] [REDACTED:internal_host]:5432 password=[REDACTED:password] "
         "postgres://admin:[REDACTED:password]@[REDACTED:internal_host]/db "
         f"Authorization: Bearer [REDACTED:bearer_token] api key [REDACTED:api_key] sha {GIT_SHA}")
    assert scan(t) == []


CLEAN_PARAGRAPH = f"""
Our caching strategy uses a write-through LRU cache in front of the store. The cache
key is derived from the commit {GIT_SHA} plus the request id {UUID}, and entries
expire after 300 seconds. We bumped the client from 1.2.3 to 1.10.0 and pinned
python 3.12. The login flow never logs the password; we only keep password_hash and
compare with hmac.compare_digest. Set max_tokens=4096 and token_budget = 8000.
Call login(username=username, password=password) and read settings.local and
threading.local() inside com.example.internal. The dev server runs on localhost:8080
and 127.0.0.1:5432; see C:\\Program Files\\App and /usr/local/bin/python. Clone
git@github.com:org/repo.git. Send the Bearer token in the Authorization header.
def get_api_key(self) -> str: return self._key  # token: str
The meeting is on 2026-11-10 and the cache holds 100 200 3000 entries.
"""


def test_clean_text_no_flags():
    assert scan(CLEAN_PARAGRAPH) == []
    assert scan("We discussed the caching strategy for the session store.") == []
    assert mask_is_clean(CLEAN_PARAGRAPH)


@pytest.mark.parametrize("text", [
    "Remember to rotate the password regularly.",
    "Password: enter it in the dialog",
    "password_hash = bcrypt.hash(password)",
    f"the key rotation commit is {GIT_SHA}",
    f"session token for request {UUID}",
    "localhost:3000",
    "version 10.2.3 released",
    "use threading.local for state",
    "import os.path",
])
def test_not_flagged(text):
    assert scan(text) == [], scan(text)


def test_overlapping_matches_merged():
    # generic key=value rule (api_key) and AWS rule (cloud_key) hit the same span
    t = f"aws_access_key_id={AWS_ID}"
    flags = scan(t)
    assert len(flags) == 1 and flags[0].kind == "cloud_key"
    # email whose domain is an internal host: union span, email wins
    t2 = "mail bob@build.corp.internal now"
    f2 = scan(t2)
    assert f2 == [Flag("email", t2.index("bob"), t2.index(" now"))]
    # mask merges caller-supplied overlapping / adjacent flags by priority
    assert mask("abcdefgh", [Flag("email", 0, 3), Flag("api_key", 2, 5)]) == "[REDACTED:api_key]fgh"
    assert mask("abcdefgh", [Flag("phone", 0, 2), Flag("local_path", 2, 4)]) == "[REDACTED:phone]efgh"


def test_flags_sorted_and_non_overlapping():
    flags = scan(ALL_SECRETS_TEXT)
    assert flags
    for a, b in zip(flags, flags[1:]):
        assert a.end < b.start
    assert all(f.kind in FLAG_KINDS and 0 <= f.start < f.end for f in flags)


def test_secret_in_multiline_private_key():
    t = f"before\n{PRIVATE_KEY}\nafter text"
    flags = scan(t)
    pk = [f for f in flags if f.kind == "private_key"]
    assert len(pk) == 1
    assert t[pk[0].start:pk[0].end] == PRIVATE_KEY
    m = mask(t, flags)
    assert m == "before\n[REDACTED:private_key]\nafter text"
    # truncated key (no END line) still has its body masked
    trunc = "-----BEGIN PRIVATE KEY-----\n" + PK_BODY_1 + "\n" + PK_BODY_2 + "\n"
    m2 = mask(trunc, scan(trunc))
    assert PK_BODY_1 not in m2 and PK_BODY_2 not in m2
    # JSON-escaped key (service-account style) is masked whole
    js = '{"private_key": "' + PRIVATE_KEY.replace("\n", "\\n") + '"}'
    m3 = mask(js, scan(js))
    assert PK_BODY_1 not in m3 and "[REDACTED:private_key]" in m3


def test_large_turn_is_fast_and_finds_secret():
    para = CLEAN_PARAGRAPH * 1
    chunk = para * (1_000_000 // len(para))
    t = chunk[: len(chunk) // 2] + f" key {ANT_KEY} " + chunk[len(chunk) // 2:]
    assert len(t) > 900_000
    t0 = time.perf_counter()
    flags = scan(t)
    elapsed = time.perf_counter() - t0
    assert elapsed < 3.0, elapsed
    assert covering(flags, t, ANT_KEY, "api_key")
    assert len(flags) == 1


@pytest.mark.parametrize("unit", [
    "a", "a.", "a@", "-", "1.", "+1 ", "key ", "password=", "@a.", "/home/",
    "C:\\Users\\", "Bearer x", "-----BEGIN PRIVATE KEY-----", "a-", "0" * 3 + "-",
    "aA1", "\\n", ":", "[REDACTED:", "eyJ.", "sk-", "xx.corp.",
])
def test_adversarial_input_is_linear(unit):
    t = unit * (300_000 // len(unit))
    t0 = time.perf_counter()
    scan(t)
    assert time.perf_counter() - t0 < 3.0


@pytest.mark.parametrize("text", [
    "", " ", "\x00", "\ud800", "\U0001F511" * 1000, "\u202e" + "password=x",
    "e\u0301" * 50, "١٢٣-٤٥٦-٧٨٩٠", "password=", "Bearer", "@", "-----BEGIN",
    "-----BEGIN PRIVATE KEY-----", "\r\n" * 10, "\ufeffkey " + ENTROPY_TOKEN,
])
def test_never_raises_on_odd_input(text):
    flags = scan(text)
    assert isinstance(flags, list)
    assert isinstance(mask(text, flags), str)
    for f in flags:
        assert 0 <= f.start < f.end <= len(text)


FAKE_VAL = "Fk3" + "x9Q" * 6  # 21 chars, mixed classes, obviously fake


@pytest.mark.parametrize("text,kind", [
    (f'githubToken = "{FAKE_VAL}"', "api_key"),
    (f'stripeSecretKey: "{FAKE_VAL}"', "api_key"),
    (f'dbPassword: "{FAKE_VAL}"', "password"),
    (f"PGPASSWORD={FAKE_VAL}", "password"),
    (f'  "SecretAccessKey": "{FAKE_VAL}",', "api_key"),
    (f'  "SessionToken": "{FAKE_VAL}",', "api_key"),
    (f'DBPassword = "{FAKE_VAL}"', "password"),
    (f"const accessToken = '{FAKE_VAL}';", "api_key"),
])
def test_camelcase_and_runtogether_key_names(text, kind):
    assert covering(scan(text), text, FAKE_VAL, kind), scan(text)


@pytest.mark.parametrize("text,secret", [
    ("PASSWORD=secret123", "secret123"),
    ("password=mypassword1", "mypassword1"),
    ("DB_PASS=superpass99", "superpass99"),
    ("password=Passw0rd!FAKE", "Passw0rd!FAKE"),
])
def test_bare_passwords_containing_keyword_are_masked(text, secret):
    m = mask(text, scan(text))
    assert secret not in m, m


@pytest.mark.parametrize("text", [
    "the keyword monkeypatch tokenizer splits text",
    "tokens = tokenize(text)",
    "password = get_password()",
    "password=password",
    "x = self.password",
    "password: str",
    "Enter your password",
    "field = form.password_field",
    "password=password_field",
    "keyTokenizer = build_tokenizer(cfg)",
])
def test_identifier_shapes_not_flagged(text):
    assert scan(text) == [], scan(text)


def test_mask_tolerates_bad_flags():
    assert mask("abc", []) == "abc"
    assert mask("abc", [Flag("email", 5, 9)]) == "abc"
    assert mask("abc", [Flag("email", 2, 1)]) == "abc"
    assert mask("abc", [Flag("email", -3, 1)]) == "[REDACTED:email]bc"
