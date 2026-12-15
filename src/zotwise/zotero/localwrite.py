"""Writing to Zotero through its local API: the one place zotwise creates anything in Zotero.

Only discovery's ticked papers are written, each as a new item in one collection (`discovery_add_collection`),
and that collection is created when it is missing. Nothing is ever changed or deleted, and the web API is never
used.

Zotero answers at the host and port of `zotero_api` (127.0.0.1:23119 by default), where every read goes too; a
host off this machine is refused, so the key never leaves it. A Zotero that can take local writes sends a `Zotero-Server-ID` header on every
local API answer; a write must send it back, with a local API key as `Zotero-API-Key` and a fresh
`Zotero-Write-Token`. The key comes from Zotero itself: `POST /api/local/authorize` opens a dialog in Zotero,
and "Always Allow" gives a key that stays valid. `zotwise zotero authorize` asks for one and stores it in the
macOS Keychain (service KEYCHAIN_SERVICE); it is read into memory only and never printed or logged.
"""

import json
import subprocess
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Dict, Mapping, Optional, Sequence, Tuple

LOCAL_ROOT = "http://127.0.0.1:23119/api/"
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")
LIBRARY = "users/0"
KEYCHAIN_SERVICE = "zotwise-zotero-local"
KEYCHAIN_ACCOUNT = "zotwise"
APP_NAME = "zotwise"
TIMEOUT_S = 30
AUTHORIZE_TIMEOUT_S = 60      # the dialog waits for a click in Zotero
STORE_HINT = "run `zotwise zotero authorize` and choose Always Allow in Zotero"

# (method, url, headers, body or None, timeout) -> (status, headers, body text); urllib by default, a fake in tests.
Send = Callable[[str, str, Mapping[str, str], Optional[bytes], float], Tuple[int, Mapping[str, str], str]]


class LocalWriteError(Exception):
    """Zotero cannot take the write: not answering, no write API, no key, or the write refused. str() is one
    line naming what to do."""


class ZoteroNotAnswering(LocalWriteError):
    """Nothing answers on the local API port."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is answered as it is, never followed: the key goes to the local port and nowhere else."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


# No proxy, whatever the environment says (an HTTP_PROXY would otherwise receive the key), and no redirects.
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def urllib_send(method: str, url: str, headers: Mapping[str, str], body: Optional[bytes],
                timeout: float) -> Tuple[int, Mapping[str, str], str]:
    request = urllib.request.Request(url, data=body, headers=dict(headers), method=method)
    try:
        with OPENER.open(request, timeout=timeout) as resp:     # noqa: S310 (a local URL, local_root)
            return resp.status, dict(resp.headers.items()), resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items()) if exc.headers else {}, exc.read().decode("utf-8", "replace")
    except (urllib.error.URLError, OSError) as exc:
        raise ZoteroNotAnswering(f"Zotero's local API does not answer ({exc})") from None


def local_root(zotero_api: Optional[str]) -> str:
    """The local API root (`http://<host>:<port>/api/`) at the host and port of `zotero_api`, as reads use;
    LOCAL_ROOT when it is not set.

    Raises:
        LocalWriteError: zotero_api names a host off this machine, where the key must never go.
    """
    if not zotero_api:
        return LOCAL_ROOT
    parts = urllib.parse.urlsplit(zotero_api)
    if parts.scheme not in ("http", "https") or parts.hostname not in LOCAL_HOSTS:
        raise LocalWriteError("zotero_api is not on this machine (localhost or 127.0.0.1), so no local write is "
                              "sent there")
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    # Host and port only: no user or password from the setting goes into the URL.
    return f"{parts.scheme}://{host}{f':{parts.port}' if parts.port else ''}/api/"


def _header(headers: Mapping[str, str], name: str) -> Optional[str]:
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return None


def server_id(send: Send = urllib_send, root: str = LOCAL_ROOT) -> Optional[str]:
    """The running Zotero's server ID; None when this Zotero has no local write API. `root` from local_root.

    Raises:
        ZoteroNotAnswering: nothing answers.
    """
    _status, headers, _body = send("GET", root, {}, None, TIMEOUT_S)
    return _header(headers, "Zotero-Server-ID")


def keychain_key(runner: Callable[..., Any] = subprocess.run) -> Optional[str]:
    """The stored local API key; None when there is none. Never echoed anywhere."""
    try:
        done = runner(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"], capture_output=True,
                      text=True, check=False)
    except OSError:
        return None
    key = (done.stdout or "").strip()
    return key if done.returncode == 0 and key else None


def authorize(send: Send = urllib_send, runner: Callable[..., Any] = subprocess.run, root: str = LOCAL_ROOT) -> bool:
    """Asks Zotero for a local API key (a dialog in Zotero) and stores a lasting one in the Keychain. Returns
    whether a lasting key was stored; one given for a single write ("Allow") is not stored.

    Raises:
        LocalWriteError: Zotero not answering, without local writes, or the request denied.
    """
    sid = server_id(send, root)
    if not sid:
        raise LocalWriteError("this Zotero has no local write API; update Zotero")
    status, _headers, body = send("POST", root + "local/authorize",
                                  {"Zotero-Server-ID": sid, "Content-Type": "application/json"},
                                  json.dumps({"appName": APP_NAME}).encode(), AUTHORIZE_TIMEOUT_S)
    if status == 403:
        raise LocalWriteError("Zotero denied the request")
    if status == 429:
        raise LocalWriteError("Zotero is limiting authorization requests; wait a minute and try again")
    if status >= 300:
        raise LocalWriteError(f"Zotero answered HTTP {status} to the authorization request")
    try:
        answer = json.loads(body)
    except ValueError:
        raise LocalWriteError("Zotero's answer to the authorization request was not JSON") from None
    if not answer.get("remember"):
        return False
    key = str(answer["key"])
    if not key.isalnum():
        raise LocalWriteError("Zotero's key has characters the Keychain command cannot take")
    # Through `security -i` on stdin, so the key is never on a command line that `ps` shows; -U updates an
    # existing item. `security -i` exits 0 even when a command fails, so the key is read back to check.
    runner(["security", "-i"], input=f"add-generic-password -U -s {KEYCHAIN_SERVICE} -a {KEYCHAIN_ACCOUNT} "
                                     f"-w {key}\n", capture_output=True, text=True, check=True)
    if keychain_key(runner) != key:
        raise LocalWriteError("the Keychain did not keep the key")
    return True


@dataclass
class LocalWriter:
    """Creates items and a collection in the local library. `key` is the local API key, `sid` the server ID."""

    key: str
    sid: str
    send: Send = urllib_send
    root: str = LOCAL_ROOT

    def _post(self, path: str, payload: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
        headers = {"Zotero-Server-ID": self.sid, "Zotero-API-Key": self.key, "Content-Type": "application/json",
                   "Zotero-Write-Token": uuid.uuid4().hex}
        status, _h, body = self.send("POST", f"{self.root}{LIBRARY}/{path}", headers,
                                     json.dumps(list(payload)).encode(), TIMEOUT_S)
        if status == 401:
            raise LocalWriteError(f"Zotero refused the local API key; {STORE_HINT}")
        if status >= 300:
            raise LocalWriteError(f"Zotero answered HTTP {status} to a write: {' '.join(body.split())[:200]}")
        try:
            answer = json.loads(body)
        except ValueError:
            # The item may exist now: the tick waits, and the next run's inventory finds it if it does.
            raise LocalWriteError("Zotero's answer to a write was not JSON") from None
        return answer if isinstance(answer, dict) else {}

    def _one(self, path: str, record: Mapping[str, Any]) -> str:
        answer = self._post(path, [record])
        done = (answer.get("successful") or {}).get("0") or {}
        key = done.get("key") or (answer.get("success") or {}).get("0")
        if not key:
            failed = (answer.get("failed") or {}).get("0") or {}
            raise LocalWriteError(f"Zotero did not create it: {failed.get('message') or 'no reason given'}")
        return str(key)

    def create_collection(self, name: str) -> str:
        """A new top-level collection; its key."""
        return self._one("collections", {"name": name})

    def create_item(self, item: Mapping[str, Any]) -> str:
        """A new item; its key."""
        return self._one("items", item)


def writer(send: Send = urllib_send, runner: Callable[..., Any] = subprocess.run,
           root: str = LOCAL_ROOT) -> LocalWriter:
    """A writer for the running Zotero at `root` (local_root).

    Raises:
        ZoteroNotAnswering: nothing answers.
        LocalWriteError: no local write API, or no key stored.
    """
    sid = server_id(send, root)
    if not sid:
        raise LocalWriteError("this Zotero has no local write API; update Zotero")
    key = keychain_key(runner)
    if not key:
        raise LocalWriteError(f"no Zotero local API key in the Keychain (service {KEYCHAIN_SERVICE}); {STORE_HINT}")
    return LocalWriter(key, sid, send, root)


__all__ = ["APP_NAME", "KEYCHAIN_SERVICE", "LOCAL_ROOT", "LocalWriteError", "LocalWriter", "STORE_HINT",
           "ZoteroNotAnswering", "authorize", "keychain_key", "local_root", "server_id", "urllib_send", "writer"]

