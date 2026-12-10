"""A network guard inside the runner: name lookups other than the ones allowed fail at once.

PaperQA2 can reach metadata services (Crossref, Semantic Scholar, OpenAlex, Unpaywall) and LiteLLM can fetch its
price map from the web. The settings turn all of that off, and this guard makes a missed default fail loudly
instead of sending a title or a question somewhere: building the index allows no host at all, a question allows
the Anthropic API only.
"""

import socket
from typing import Any, Callable, FrozenSet, Iterable

ANTHROPIC_HOST = "api.anthropic.com"


class BlockedHost(OSError):
    """A lookup of a host the runner may not reach."""


_original: Callable[..., Any] = socket.getaddrinfo


def install(allowed: Iterable[str]) -> FrozenSet[str]:
    """Replaces socket.getaddrinfo for this process. Local addresses stay reachable (nothing listens there that
    the runner uses, and some libraries probe them); every other name not in `allowed` raises BlockedHost."""
    hosts = frozenset(h.lower() for h in allowed)

    def guarded(host: Any, *args: Any, **kwargs: Any) -> Any:
        name = host.decode() if isinstance(host, bytes) else str(host or "")
        if name.lower() in hosts or name in ("localhost", "127.0.0.1", "::1", ""):
            return _original(host, *args, **kwargs)
        raise BlockedHost(f"network blocked in the PaperQA2 runner: {name}")

    socket.getaddrinfo = guarded
    return hosts
