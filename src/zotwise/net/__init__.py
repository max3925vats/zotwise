"""The shared HTTP layer for references and discovery: per-host rate limits, in-flight caps and retries."""

from .hosts import HostProfile, HostState, host, reset_hosts
from .http import Blocked, BudgetExhausted, HttpClient, JsonClient, NetworkError, workers_of
from .limits import InFlightCap, Prefetch, RateLimiter, map_ordered
from .services import CROSSREF_API, OPENALEX_API, crossref_client, europepmc_client, openalex_client

__all__ = [
    "Blocked", "BudgetExhausted", "CROSSREF_API", "HostProfile", "HostState", "HttpClient", "InFlightCap",
    "JsonClient", "NetworkError", "OPENALEX_API", "Prefetch", "RateLimiter", "crossref_client", "europepmc_client",
    "host", "map_ordered",
    "openalex_client", "reset_hosts", "workers_of",
]
