"""Google Scholar Alerts: read-only IMAP reader, raw cache, parser and matching.

Addresses never leave config.toml: every row, path and output line names an account by its tag
(`zotwise.config.account_tag`).
"""

from .cache import alerts_raw_dir, msg_uid
from .imap import AlertAccessError, FetchResult, ImapRefused, fetch, keychain_password

__all__ = ["AlertAccessError", "FetchResult", "ImapRefused", "alerts_raw_dir", "fetch", "keychain_password",
           "msg_uid"]
