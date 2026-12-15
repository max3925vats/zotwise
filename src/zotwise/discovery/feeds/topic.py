"""The topic feed: OpenAlex works in the window on the library's topics.

At most 10 topic IDs per request: more than 10 values on topic IDs drops OpenAlex to 1 request per second.
The topic list itself is topics.ensure_topic_list's. The sighting detail is the work's highest scored topic
among the batch's, empty when none of its listed topics is. With the `primary_topic` cut on the filter is on `primary_topic.id` and the
detail is the work's primary topic.
"""

from typing import Sequence

from ...net.services import OPENALEX_API
from ..records import from_openalex, short_openalex_id
from ..worktypes import OPENALEX_TYPE_FILTER
from .author import OPENALEX_SELECT
from .common import Clients, FeedResult, Window, batches, openalex_dates, openalex_pages

NAME = "topic"
IDS_PER_REQUEST = 10
NO_TOPIC = ""      # sighting detail of a work none of whose listed topics is in its batch


def topic_feed(window: Window, clients: Clients, topic_ids: Sequence[str], result: FeedResult,
               types_cut: bool = False, primary: bool = False, bounded: bool = False) -> None:
    """`types_cut`: kept work types only; `primary`: by primary topic only;
    `bounded`: both ends of the window by publication date (the backfill)."""
    field = "primary_topic.id" if primary else "topics.id"
    types = f",{OPENALEX_TYPE_FILTER}" if types_cut else ""
    for ids in batches(list(topic_ids), IDS_PER_REQUEST):
        params = {"filter": f"{field}:{'|'.join(ids)},{openalex_dates(window, bounded)}{types}",
                  "select": f"{OPENALEX_SELECT},topics"}
        for work in openalex_pages(clients.openalex, result, f"{OPENALEX_API}/works", params):
            cand = from_openalex(work)
            if primary and cand is not None and cand.primary_topic in ids:
                result.add(cand, cand.primary_topic)
                continue
            ours = [s for s in (short_openalex_id(t.get("id")) for t in work.get("topics") or []) if s in ids]
            # OpenAlex lists only a work's top topics, so a work can come back on a batch topic it does not
            # list; then the sighting names no topic rather than one the paper does not have.
            result.add(cand, ours[0] if ours else NO_TOPIC)
