"""config.example.toml loads as a config, and holds placeholders, never a personal value.

A new install copies it to config.toml, so it must parse with every key the loader knows; and since it ships
publicly, no value in it may be a real path, address or key.
"""

import re
import tomllib
from pathlib import Path

from zotwise.config import load_config

EXAMPLE = Path(__file__).resolve().parent.parent / "config.example.toml"

HOME_PATH = re.compile(r"/(?:Users|home)/(?!example\b)[^/\s\"']+")
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
SECRET_SHAPES = (re.compile(r"sk-ant-[A-Za-z0-9_-]{6,}"), re.compile(r"\bhf_[A-Za-z0-9]{20,}"))
# The template's own placeholder forms, which `zotwise doctor` looks for.
PLACEHOLDER = re.compile(r'"(/path/to/[^"]*|<[^">]*>[^"]*)"')


def test_the_example_loads_as_a_config(tmp_path):
    copy = tmp_path / "config.toml"
    copy.write_text(EXAMPLE.read_text(encoding="utf-8"), encoding="utf-8")
    cfg = load_config(copy)
    assert str(cfg.vault_root).startswith("/path/to/")
    assert cfg.crossref_mailto in (None, "") and cfg.arxiv_mailto in (None, "") and not cfg.check_known_bad


def test_no_value_is_one_the_leak_scan_would_catch():
    for number, line in enumerate(EXAMPLE.read_text(encoding="utf-8").splitlines(), start=1):
        assert not HOME_PATH.search(line), f"line {number}: a home path"
        assert not EMAIL.search(line), f"line {number}: an email address"
        assert not any(p.search(line) for p in SECRET_SHAPES), f"line {number}: a secret-shaped value"


def test_secrets_and_addresses_are_empty_or_placeholders():
    raw = tomllib.loads(EXAMPLE.read_text(encoding="utf-8"))
    for key in ("crossref_mailto", "arxiv_mailto", "openalex_api_key", "s2_api_key", "hf_token"):
        assert raw.get(key, "") == "", key
    for key in ("scholar_imap_user", "scholar_imap_backlog_users", "scholar_imap_hosts", "scholar_imap_mailboxes"):
        assert key not in raw, f"{key} is set; it should only appear commented, as a placeholder"
    assert PLACEHOLDER.search(f'"{raw["vault_root"]}"')


def test_every_commented_personal_example_is_a_placeholder():
    text = EXAMPLE.read_text(encoding="utf-8")
    for key in ("crossref_mailto", "arxiv_mailto", "openalex_api_key", "s2_api_key", "hf_token", "scholar_imap_user",
                "anthropic_key_expires", "check_known_bad"):
        commented = [line for line in text.splitlines() if line.startswith(f"# {key} = ")]
        assert commented and all(PLACEHOLDER.search(line) for line in commented), key


def test_each_contact_address_names_the_one_service_it_is_sent_to():
    # One address in both keys is then a visible choice, not a leak from one service to another.
    lines = EXAMPLE.read_text(encoding="utf-8").splitlines()
    for key, only in (("crossref_mailto", "Crossref only"), ("arxiv_mailto", "arXiv only")):
        at = next(i for i, line in enumerate(lines) if line.startswith(f"{key} = "))
        comment = []
        for line in reversed(lines[:at]):
            if not line.startswith("#"):
                break
            comment.insert(0, line)
        assert only in " ".join(comment), key


def test_the_triage_fallback_says_it_follows_a_real_limit_not_a_cap_within_the_cap_per_run() -> None:
    text = EXAMPLE.read_text(encoding="utf-8")
    assert 'triage_fallback = "none"' in text
    block = text.split("triage_fallback = ", 1)[1].split("# Parallelism", 1)[0]
    assert "usage-limit rejection" in block and "never at a usage cap" in block and "api_usd_cap_per_run" in block
    assert "off by default" in block
    for doc in ("docs/configuration.md", "docs/how-it-works/discovery.md"):
        page = (EXAMPLE.parent / doc).read_text(encoding="utf-8")
        assert "usage-limit rejection" in page and "api_usd_cap_per_run" in page, doc
