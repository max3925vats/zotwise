"""The author feed: OpenAlex works of the confirmed followed authors.

Every OpenAlex ID of every confirmed author, up to 50 IDs per request (OpenAlex takes 100 OR values; 50
keeps each URL short). The sighting detail is the followed author's name.
"""

from typing import Dict, Sequence

from ...net.services import OPENALEX_API
from ..lists import Author
from ..records import OPENALEX_SELECT, from_openalex, short_openalex_id
from ..worktypes import OPENALEX_TYPE_FILTER
from .common import Clients, FeedResult, Window, batches, openalex_dates, openalex_pages

NAME = "author"
IDS_PER_REQUEST = 50


def author_feed(window: Window, clients: Clients, authors: Sequence[Author], result: FeedResult,
                types_cut: bool = False, bounded: bool = False) -> None:
    """`types_cut`: ask OpenAlex for the kept work types only; `bounded`: both ends of the window
    by publication date (the backfill)."""
    owner: Dict[str, str] = {i: a.name for a in authors for i in a.openalex_ids}
    types = f",{OPENALEX_TYPE_FILTER}" if types_cut else ""
    for ids in batches(list(owner), IDS_PER_REQUEST):
        params = {"filter": f"authorships.author.id:{'|'.join(ids)},"
                            f"{openalex_dates(window, bounded)}{types}",
                  "select": OPENALEX_SELECT}
        for work in openalex_pages(clients.openalex, result, f"{OPENALEX_API}/works", params):
            followed = [owner[s] for s in (short_openalex_id((a.get("author") or {}).get("id"))
                                           for a in work.get("authorships") or []) if s in ids]
            # A work whose authorships miss the followed profile (a merged or changed ID) is still named by a
            # followed author of this request, never by a raw OpenAlex ID.
            result.add(from_openalex(work), followed[0] if followed else owner[ids[0]])
