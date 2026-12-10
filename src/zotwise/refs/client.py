"""References' view of the shared HTTP layer: the OpenAlex and Crossref clients.

Crossref and OpenAlex are reached only through `zotwise.net`, whose per-host limits are shared with
discovery. Tests replace a client with a fake that has the same `get`.
"""

from ..net.http import RETRIES, RETRY_AFTER_CAP_S, TIMEOUT_S, Blocked, BudgetExhausted, HttpClient, JsonClient, \
    NetworkError, workers_of
from ..net.services import CROSSREF_API, OPENALEX_API, crossref_client, openalex_client

__all__ = [
    "Blocked", "BudgetExhausted", "CROSSREF_API", "HttpClient", "JsonClient", "NetworkError", "OPENALEX_API",
    "RETRIES", "RETRY_AFTER_CAP_S", "TIMEOUT_S", "crossref_client", "openalex_client", "workers_of",
]
