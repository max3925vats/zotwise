"""`discovery alerts fixture`: a scrubbed copy of one cached alert, safe to keep as a test fixture.

Dropped headers: To, Cc, Delivered-To, Received, Return-Path, Message-ID, every `X-` header, and the routing and
signature headers that carry addresses or tokens (ARC-*, Received-SPF, DKIM-Signature). Of the
Authentication-Results headers only the receiver's block is kept (what the sender check reads), reduced to its
authserv-id and its `dkim=` results with `header.d` and `header.i`; `header.b`, `smtp.mailfrom`, `spf` and
`dmarc` details go.
In every text part and every header left (List-Unsubscribe among them), Scholar's tracking values (`email_for_op`, `alert_id`, `scisig`, `hist`, `ei`, `d`, `info`,
`citsig`) become `X`, and every configured account address (plain or percent-encoded) becomes
`alerts@example.org`. A copy that still holds an address is not written; that check reads the decoded headers and
text parts with HTML entities unescaped (`&#64;`), as well as the raw bytes.

The copy goes to `<data_dir>/discovery/alert_fixtures/<msg_uid>.eml`, never inside the repo unless git ignores
that folder (the default `data/` is ignored).
"""

import email
import email.parser
import email.policy
import html
import re
import subprocess
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Callable, List, Tuple
from urllib.parse import quote

from ...config import REPO_ROOT, Config
from ..store import open_store_readonly, store_path
from .verify import RECEIVER_IDS, parse_auth_results, receiver_block

FIXTURE_DIR = "alert_fixtures"
PLACEHOLDER = "alerts@example.org"
TOKENS = ("email_for_op", "alert_id", "scisig", "hist", "ei", "d", "info", "citsig")
_TOKEN = re.compile(r"([?&](?:amp;)?(?:" + "|".join(TOKENS) + r")=)[^&\"'\s<>#]*")
DROP = ("to", "cc", "delivered-to", "received", "return-path", "message-id", "authentication-results",
        "received-spf", "dkim-signature")
AUTH_RESULTS = "Authentication-Results"


class FixtureError(Exception):
    """The message is not cached, the destination is inside the repo, or the copy still holds an address."""


def _replace_addresses(text: str, addresses: List[str]) -> str:
    for addr in addresses:
        for form in {addr, quote(addr, safe=""), quote(addr)}:
            text = re.sub(re.escape(form), PLACEHOLDER, text, flags=re.I)
    return text


def scrub_text(text: str, addresses: List[str]) -> str:
    return _replace_addresses(_TOKEN.sub(r"\1X", text), addresses)


def reduced_auth_results(value: str) -> str:
    """The first verdict header cut to what the sender check reads: authserv-id and dkim results' d and i."""
    authserv, results = parse_auth_results(value)
    parts = [authserv or "unknown"]
    for method, result, props in results:
        if method != "dkim":
            continue
        part = f"dkim={result}"
        for key in ("header.i", "header.d"):
            if props.get(key):
                part += f" {key}={props[key]}"
        parts.append(part)
    return "; ".join(parts) if len(parts) > 1 else f"{parts[0]}; none"


def _verdict_headers(raw: bytes) -> List[str]:
    """The receiver's block (verify.receiver_block, with the ids of the host whose receiver wrote the first
    header), or the first header when it is no known receiver's: what the sender check reads."""
    headers = email.parser.BytesHeaderParser(policy=email.policy.compat32).parsebytes(raw)
    values: List[Tuple[str, Any]] = [(k, v) for k, v in headers.items() if k.lower() == AUTH_RESULTS.lower()]
    texts = [str(v) for _, v in values]
    first = parse_auth_results(texts[0])[0] if texts else ""
    ids = next((ids for ids in RECEIVER_IDS.values() if first in ids), frozenset())
    block = texts[:len(receiver_block(texts, ids))]
    return block or texts[:1]


def scrub_message(raw: bytes, addresses: List[str]) -> bytes:
    kept = _verdict_headers(raw)
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    assert isinstance(msg, EmailMessage)
    for name in {k.lower() for k in msg.keys()}:
        if name in DROP or name.startswith("x-") or name.startswith("arc-"):
            del msg[name]
    for value in kept:
        # The only Authentication-Results headers left, in their order, so the parser reads the same block.
        msg[AUTH_RESULTS] = reduced_auth_results(value)
    for name in list(dict.fromkeys(msg.keys())):
        values = msg.get_all(name) or []
        scrubbed = [scrub_text(str(v), addresses) for v in values]
        if scrubbed != [str(v) for v in values]:
            del msg[name]
            for v in scrubbed:
                msg[name] = v
    for part in msg.walk():
        if part.get_content_maintype() != "text" or part.is_multipart():
            continue
        assert isinstance(part, EmailMessage)
        content = part.get_content()
        part.set_content(scrub_text(content, addresses), subtype=part.get_content_subtype())
    out = bytes(msg)
    if _holds_address(out, addresses):
        raise FixtureError("the scrubbed copy still holds an account address; nothing written")
    return out


def _holds_address(out: bytes, addresses: List[str]) -> bool:
    """Whether any address survives, looked for where encoding could hide it: the raw bytes, and the decoded
    headers and text parts (quoted-printable or base64 undone) with HTML entities unescaped."""
    msg = email.message_from_bytes(out, policy=email.policy.default)
    texts = [out.decode("utf-8", "replace")] + [f"{k}: {v}" for k, v in msg.items()]
    for part in msg.walk():
        if part.get_content_maintype() == "text" and not part.is_multipart():
            assert isinstance(part, EmailMessage)
            texts.append(part.get_content())
    text = html.unescape("\n".join(texts)).lower()
    return any(form.lower() in text for addr in addresses for form in (addr, quote(addr, safe="")))


def _inside_repo_unignored(path: Path, runner: Callable[..., Any]) -> bool:
    try:
        path.resolve().relative_to(REPO_ROOT.resolve())
    except ValueError:
        return False
    try:
        done = runner(["git", "-C", str(REPO_ROOT), "check-ignore", "-q", str(path)], capture_output=True, check=False)
    except OSError:
        return True
    return done.returncode != 0        # 0: git ignores it


def write_fixture(cfg: Config, msg_uid: str, runner: Callable[..., Any] = subprocess.run) -> Path:
    folder = cfg.data_dir / "discovery" / FIXTURE_DIR
    if _inside_repo_unignored(folder, runner):
        raise FixtureError(f"{folder} is inside the repo and not ignored by git: fixtures from real messages are "
                           "never committed; set data_dir outside the repo or keep it ignored")
    conn = open_store_readonly(store_path(cfg.data_dir))
    if conn is None:
        raise FixtureError("no discovery store yet: run `discovery alerts fetch` first")
    try:
        row = conn.execute("SELECT path FROM alert_messages WHERE msg_uid = ?", (msg_uid,)).fetchone()
    finally:
        conn.close()
    if row is None:
        raise FixtureError(f"no cached message {msg_uid}; `discovery alerts status --verbose` lists unparsed ones")
    try:
        raw = (cfg.data_dir / row[0]).read_bytes()
    except OSError:
        raise FixtureError(f"the cache file of {msg_uid} is missing") from None
    addresses = [a for a in (cfg.scholar_imap_user, *cfg.scholar_imap_backlog_users) if a]
    scrubbed = scrub_message(raw, addresses)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{msg_uid}.eml"
    path.write_bytes(scrubbed)
    return path


def refresh_fixtures(cfg: Config, runner: Callable[..., Any] = subprocess.run) -> Tuple[List[Path], List[str]]:
    """`alerts fixture --refresh`: rewrites every file in `alert_fixtures/` from its cached message under the
    current rules. Returns (rewritten, failed lines); a fixture whose message is no longer cached is left as is."""
    folder = cfg.data_dir / "discovery" / FIXTURE_DIR
    done: List[Path] = []
    failed: List[str] = []
    for old in sorted(folder.glob("*.eml")):
        try:
            done.append(write_fixture(cfg, old.stem, runner))
        except FixtureError as exc:
            failed.append(f"{old.stem}: {exc}")
    return done, failed
