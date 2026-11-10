"""Static front end: vendored library integrity and the rules that keep stored text inert."""

import hashlib
import re
from importlib import resources

import pytest

STATIC = resources.files("acki_kg.viewer").joinpath("static")
OWN_FILES = ["index.html", "app.js", "style.css"]


def text(name):
    return STATIC.joinpath(name).read_text(encoding="utf-8")


def test_vendored_cytoscape_matches_recorded_sha256_and_licence_present():
    vendor = text("VENDOR.md")
    recorded = re.search(r"sha256:\s*([0-9a-f]{64})", vendor).group(1)
    assert re.search(r"version:\s*\d+\.\d+\.\d+", vendor)
    actual = hashlib.sha256(STATIC.joinpath("cytoscape.min.js").read_bytes()).hexdigest()
    assert actual == recorded
    licence = text("LICENSE")
    assert "Permission is hereby granted" in licence and "Cytoscape" in licence


@pytest.mark.parametrize("sink", ["innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"])
def test_app_js_has_no_html_injection_sinks(sink):
    assert sink not in text("app.js")


def test_index_has_no_inline_script_style_or_event_attributes():
    page = text("index.html")
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", page)  # every script has a src
    assert " style=" not in page and "<style" not in page
    assert not re.search(r"\son[a-z]+\s*=", page)
    assert "javascript:" not in page


@pytest.mark.parametrize("name", OWN_FILES)
def test_own_files_reference_no_external_hosts(name):
    body = text(name)
    assert not re.search(r"https?://", body)
    assert not re.search(r"""["'(=]\s*//[A-Za-z]""", body)  # protocol-relative URLs


def test_index_references_only_same_origin_assets():
    page = text("index.html")
    refs = re.findall(r"""(?:src|href)=["']([^"']+)["']""", page)
    assert refs and all(r.startswith("/static/") for r in refs)
    for r in refs:
        assert STATIC.joinpath(r.rsplit("/", 1)[1]).is_file()


def test_package_data_includes_static():
    names = {p.name for p in STATIC.iterdir()}
    assert {"index.html", "app.js", "style.css", "cytoscape.min.js", "LICENSE", "VENDOR.md"} <= names
