"""Dollars for one call from Anthropic's token counts, at the rates zotwise sends in the job.

Standard library only, so zotwise's own tests can check this arithmetic against its price table without the
bench environment.
"""

from typing import Mapping

from .job import Rates


def usd(rates: Rates, usage: Mapping[str, int]) -> float:
    """Dollars for one usage record. Cache writes split by duration are priced per duration; an unsplit
    remainder at the 5-minute rate, the only cache PaperQA2 asks for."""
    written = usage.get("cache_creation_input_tokens", 0)
    w5, w1 = usage.get("cache_creation_5m_input_tokens", 0), usage.get("cache_creation_1h_input_tokens", 0)
    unsplit = max(0, written - w5 - w1)
    return (usage.get("input_tokens", 0) * rates.input + usage.get("output_tokens", 0) * rates.output
            + usage.get("cache_read_input_tokens", 0) * rates.cache_read
            + (w5 + unsplit) * rates.write_5m + w1 * rates.write_1h)
