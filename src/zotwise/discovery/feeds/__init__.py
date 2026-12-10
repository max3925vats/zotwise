"""The feeds built so far, one module each."""

from .author import author_feed
from .citation import CitationStats, citation_feed
from .common import Clients, FeedResult, Window
from .europepmc import europepmc_feed
from .journal import journal_feed
from .preprint import preprint_feed
from .s2_recs import S2Stats, s2_recs_feed
from .scholar_alert import AlertSource, AlertStats, link_listings, scholar_alert_feed
from .topic import topic_feed

# Run order: the cheap, certain feeds first, so a budget running out costs the broad ones; s2_recs, then the
# weekly-only seed and findpapers feeds, last.
BUILT = ("journal", "author", "scholar_alert", "topic", "europepmc", "preprint", "s2_recs", "citation", "s2_similar",
         "keyword")

__all__ = ["AlertSource", "AlertStats", "BUILT", "CitationStats", "Clients", "FeedResult", "S2Stats", "Window", "author_feed",
           "citation_feed", "europepmc_feed", "journal_feed", "link_listings", "preprint_feed", "s2_recs_feed", "scholar_alert_feed",
           "topic_feed"]
