from acki_kg.quotes import normalize_for_match, validate_quote


def test_matches_across_whitespace_and_line_endings():
    text = "We decided to\r\nuse   SQLite\tfor the\n\nlocal store because it ships with Python."
    assert validate_quote("use SQLite for the local store", text, min_chars=12)
    assert validate_quote("We decided to use sqlite", text, min_chars=12)  # case-insensitive
    assert validate_quote("  use sqlite\nfor the  ", text, min_chars=12)
    assert normalize_for_match("a\r\n b  c​") == "a b c"


def test_matches_smart_quotes_and_unicode_forms():
    text = "He said “don’t use the ﬁle cache” — it’s flaky."
    assert validate_quote("said \"don't use the file cache\" - it's flaky", text, min_chars=12)
    # Composed vs decomposed forms and fullwidth letters normalize together.
    assert validate_quote("café résumé plan", "the café résumé plan", min_chars=12)
    assert validate_quote("ＳＱＬｉｔｅ backend", "the SQLite backend", min_chars=12)


def test_short_quote_rejected():
    text = "use sqlite for storage"
    assert not validate_quote("sqlite", text, min_chars=12)
    assert not validate_quote("   sqlite \n\n   ", text, min_chars=12)  # whitespace does not count
    assert not validate_quote("", text, min_chars=12)
    assert validate_quote("sqlite for storage", text, min_chars=12)


def test_absent_quote_rejected():
    text = "We decided to use SQLite for the local store."
    assert not validate_quote("We decided to use Postgres", text, min_chars=12)
    assert not validate_quote("decided to use SQLite for the local store!", text, min_chars=12)
    assert not validate_quote("decidedtouse sqlite", text, min_chars=12)  # whitespace is not erased
    assert not validate_quote("We decided to use SQLite", "", min_chars=12)
    assert not validate_quote("[REDACTED:api_key] here", "key [REDACTED:password] here", min_chars=12)
