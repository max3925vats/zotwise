"""Sender check for cached Scholar Alerts. Stdlib only, offline.

A cached message is an alert only if both hold:

- **Exact sender.** Exactly one From header holding exactly one address, and that address (lower-cased) is
  `scholaralerts-noreply@google.com`. The display name and comments are ignored, so an address that only
  appears there does not count.
- **The receiving server's DKIM verdict.** Google rotates its DKIM keys, so old signatures can no longer be
  checked against DNS, and the cache is read offline. The receiving server recorded its own check when the
  message arrived, in the `Authentication-Results` headers it prepended. Only the receiver's block is read:
  the headers from the top whose authserv-ids are the receiver's own (RECEIVER_IDS, per host the message was
  read from, taken from the account's config, never from the message), stopping at the first that is not.
  Anything below the block came with the message and can be forged. Gmail writes one header (mx.google.com),
  so its block is the first header; iCloud splits its verdict over five (bimi, arc, dmarc, dkim-verifier and
  spf, each `<name>.icloud.com`), with DKIM in `dkim-verifier.icloud.com`. The first header of the block whose
  authserv-id is trusted for the host (TRUSTED_AUTHSERV) is the verdict, and it must hold a `dkim=pass` whose
  `header.d` is a Google domain or whose `header.i` ends in `@` and a Google domain. A first header that is not
  the receiver's, or a block with no trusted header, is `not_trusted_verdict`.

`ARC-Authentication-Results` and `DKIM-Signature` are never trusted on their own. Nothing is relaxed for
forwarded mail: a forwarded copy keeps Google's signature, so its receiving server's verdict should pass.
"""

import email.parser
import email.policy
import re
from dataclasses import dataclass
from email.utils import getaddresses
from typing import Dict, FrozenSet, List, Optional, Tuple

SENDER = "scholaralerts-noreply@google.com"
GMAIL_HOST, ICLOUD_HOST = "imap.gmail.com", "imap.mail.me.com"
HOSTS = (GMAIL_HOST, ICLOUD_HOST)
# The authserv-ids each receiving server writes on arrival, per host the message was read from. iCloud's were
# read from the 1,874 cached iCloud alerts: every one carries the same five, in this order, above
# the forwarding Gmail's mx.google.com header.
RECEIVER_IDS: Dict[str, FrozenSet[str]] = {
    GMAIL_HOST: frozenset({"mx.google.com"}),
    ICLOUD_HOST: frozenset({"bimi.icloud.com", "arc.icloud.com", "dmarc.icloud.com", "dkim-verifier.icloud.com",
                            "spf.icloud.com"}),
}
# The receiver's header that holds its DKIM verdict, trusted per host.
TRUSTED_AUTHSERV: Dict[str, FrozenSet[str]] = {
    GMAIL_HOST: frozenset({"mx.google.com"}),
    ICLOUD_HOST: frozenset({"dkim-verifier.icloud.com"}),
}
GOOGLE_DOMAINS = ("google.com", "scholar.google.com")
# Reject reasons, in the order they are checked.
FROM, NO_AUTH_RESULTS, NOT_TRUSTED, DKIM_FAIL, DKIM_DOMAIN = (
    "from", "no_auth_results", "not_trusted_verdict", "dkim_fail", "dkim_domain")
REASONS = (FROM, NO_AUTH_RESULTS, NOT_TRUSTED, DKIM_FAIL, DKIM_DOMAIN)
_FOLD = re.compile(r"\r?\n[ \t]+")

AuthResult = Tuple[str, str, Dict[str, str]]     # (method, result, {property: value})


@dataclass(frozen=True)
class Verdict:
    """The check's outcome. `authserv_id` and `dkim_domains` are reported (not personal); nothing else is kept."""

    reason: Optional[str]                    # None when the message passes
    authserv_id: Optional[str] = None
    dkim_domains: Tuple[str, ...] = ()       # header.d (or header.i's domain) of every dkim=pass in the header

    @property
    def ok(self) -> bool:
        return self.reason is None


def _unfold(value: str) -> str:
    return _FOLD.sub(" ", value).strip()


def sender_ok(from_headers: List[str]) -> bool:
    """Exactly one From header with exactly one address, equal to SENDER; display names are ignored."""
    if len(from_headers) != 1:
        return False
    pairs = getaddresses([_unfold(from_headers[0])])
    if len(pairs) != 1:
        return False
    return pairs[0][1].strip().lower() == SENDER


def _strip_comments(text: str) -> str:
    """Drops RFC 5322 comments (nested parentheses), leaving quoted strings alone."""
    out: List[str] = []
    depth, quoted, escaped = 0, False, False
    for ch in text:
        if escaped:
            escaped = False
            if depth == 0:
                out.append(ch)
            continue
        if ch == "\\":
            escaped = True
            if depth == 0:
                out.append(ch)
            continue
        if quoted:
            out.append(ch)
            quoted = ch != '"'
            continue
        if ch == "(":
            depth += 1
        elif ch == ")" and depth:
            depth -= 1
        elif depth == 0:
            out.append(ch)
            quoted = ch == '"'
    return "".join(out)


def _split(text: str, sep: str) -> List[str]:
    """Splits on `sep` outside quoted strings."""
    parts: List[str] = []
    cur: List[str] = []
    quoted = False
    for ch in text:
        if ch == '"':
            quoted = not quoted
        if ch == sep and not quoted:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    return parts


def parse_auth_results(value: str) -> Tuple[str, List[AuthResult]]:
    """(authserv-id, results) of one Authentication-Results header (RFC 8601), lower-cased."""
    parts = _split(_strip_comments(_unfold(value)), ";")
    head = parts[0].split()
    authserv = head[0].lower() if head else ""
    results: List[AuthResult] = []
    for part in parts[1:]:
        tokens = part.split()
        if not tokens or "=" not in tokens[0]:
            continue        # "none", or an empty part
        method, _, result = tokens[0].partition("=")
        props: Dict[str, str] = {}
        for token in tokens[1:]:
            key, eq, val = token.partition("=")
            if eq:
                props[key.lower()] = val.strip('"').lower()
        results.append((method.split("/")[0].lower(), result.lower(), props))
    return authserv, results


def _dkim_domain(props: Dict[str, str]) -> Optional[str]:
    if props.get("header.d"):
        return props["header.d"]
    ident = props.get("header.i", "")
    return ident.rpartition("@")[2] or None if "@" in ident else None


def _google(props: Dict[str, str]) -> bool:
    if props.get("header.d") in GOOGLE_DOMAINS:
        return True
    ident = props.get("header.i", "")
    return any(ident.endswith("@" + d) for d in GOOGLE_DOMAINS)


def receiver_block(auth_headers: List[str], ids: FrozenSet[str]) -> List[Tuple[str, List[AuthResult]]]:
    """The parsed headers from the top while their authserv-id is in `ids`."""
    block: List[Tuple[str, List[AuthResult]]] = []
    for value in auth_headers:
        authserv, results = parse_auth_results(value)
        if authserv not in ids:
            break
        block.append((authserv, results))
    return block


def verify_headers(from_headers: List[str], auth_headers: List[str], host: str) -> Verdict:
    """The verdict from the message's From headers and its Authentication-Results headers, in message order."""
    if not sender_ok(from_headers):
        return Verdict(FROM)
    if not auth_headers:
        return Verdict(NO_AUTH_RESULTS)
    trusted = TRUSTED_AUTHSERV.get(host, frozenset())
    block = receiver_block(auth_headers, RECEIVER_IDS.get(host, frozenset()))
    verdict = next(((a, r) for a, r in block if a in trusted), None)
    if verdict is None:
        authserv, results = parse_auth_results(auth_headers[0])      # reported: the first header seen
        passes = [props for method, result, props in results if method == "dkim" and result == "pass"]
        return Verdict(NOT_TRUSTED, authserv or None, tuple(sorted({d for d in map(_dkim_domain, passes) if d})))
    authserv, results = verdict
    passes = [props for method, result, props in results if method == "dkim" and result == "pass"]
    domains = tuple(sorted({d for d in (_dkim_domain(p) for p in passes) if d}))
    if not passes:
        return Verdict(DKIM_FAIL, authserv, domains)
    if not any(_google(p) for p in passes):
        return Verdict(DKIM_DOMAIN, authserv, domains)
    return Verdict(None, authserv, domains)


def verify(raw: bytes, host: str = GMAIL_HOST) -> Verdict:
    """The verdict on one raw message read from `host` (the account's IMAP host, from config)."""
    headers = email.parser.BytesHeaderParser(policy=email.policy.compat32).parsebytes(raw)
    return verify_headers([str(v) for v in headers.get_all("From") or []],
                          [str(v) for v in headers.get_all("Authentication-Results") or []], host)


__all__ = ["GMAIL_HOST", "HOSTS", "ICLOUD_HOST", "REASONS", "RECEIVER_IDS", "SENDER", "TRUSTED_AUTHSERV", "Verdict",
           "parse_auth_results", "receiver_block", "sender_ok", "verify", "verify_headers"]
