# Acknowledgements

zotwise was built with [Claude Code](https://claude.com/claude-code) and stands on the work below. Each runtime
library's licence is listed in `THIRD_PARTY.md` in the repository.

## Models

| Model | By | What zotwise uses it for |
|---|---|---|
| [Claude Opus 5.6](https://www.anthropic.com/claude) | Anthropic | Extraction, concept merges, summaries, equations, naming the concept map and answering questions |
| [Claude Opus 5.5](https://www.anthropic.com/claude) | Anthropic | The same steps before Opus 5.6: it wrote most of the extractions the project was built on; now an example in the opt-in refusal fallback |
| [Claude Opus 5](https://www.anthropic.com/claude) | Anthropic | Discovery triage, and the opt-in refusal fallback |
| [SPECTER2](https://huggingface.co/allenai/specter2_base) | Allen Institute for AI | Paper embeddings for related papers and discovery scoring |
| [bge-base-en-v1.5](https://huggingface.co/BAAI/bge-base-en-v1.5) | BAAI | The alternative embedding model in `zotwise related compare` |

## Apps

| App | What zotwise uses it for |
|---|---|
| [Zotero](https://www.zotero.org) | The library: items, collections and PDFs, read through its local API |
| [Obsidian](https://obsidian.md) | Where the notes, concept pages and run notes are read |
| [Claude Code](https://claude.com/claude-code) | Runs every model step as a session, and was used to build zotwise |
| [Claude desktop app](https://claude.ai/download) | Where you ask questions through `zotwise mcp` |

## Data services

| Service | What zotwise uses it for |
|---|---|
| [OpenAlex](https://openalex.org) | Reference lists, retraction flags, abstracts, topics, followed authors and citing works |
| [Crossref](https://www.crossref.org) | Matching key citations to DOIs, journal tables of contents and preprints |
| [Semantic Scholar](https://www.semanticscholar.org) | Recommendations, similar papers and keyword search for discovery |
| [Europe PMC](https://europepmc.org) | Query feeds for discovery |
| [arXiv](https://arxiv.org) | Keyword search for discovery, through findpapers |
| [PubMed](https://pubmed.ncbi.nlm.nih.gov) | Similar papers for discovery, through findpapers |
| [Hugging Face](https://huggingface.co) | The one-time download of the embedding model |
| [Anthropic API](https://docs.anthropic.com) | The optional Batch API routes |

## Tools for the Markdown input option

| Project | What zotwise uses it for |
|---|---|
| [Docling](https://github.com/docling-project/docling) | Converts PDFs to Markdown for the experimental Markdown inputs |
| [zotero-docling](https://github.com/max3925vats/zotero-docling) | Runs Docling from Zotero and saves the Markdown as an attachment zotwise can read |

## Libraries

| Library | What zotwise uses it for |
|---|---|
| [findpapers](https://github.com/jonatasgrosman/findpapers) | The similar-paper and keyword discovery feeds |
| [MCP Python SDK](https://modelcontextprotocol.io) | The ask tool server |
| [Anthropic Python SDK](https://github.com/anthropics/anthropic-sdk-python) | Batch API requests |
| [pypdf](https://github.com/py-pdf/pypdf) | Page counts, page text for the integrity checks, and PDF pages for the ask tools |
| [fontTools](https://github.com/fonttools/fonttools) | Used by pypdf to read the encoding of CFF Type 1 fonts, so page text from such PDFs comes out right |
| [RapidFuzz](https://github.com/rapidfuzz/RapidFuzz) | Fuzzy matching of quotes, titles and alert listings |
| [ruamel.yaml](https://sourceforge.net/p/ruamel-yaml/) | Note frontmatter, updated in place with comments kept |
| [Transformers](https://github.com/huggingface/transformers), [adapters](https://github.com/adapter-hub/adapters), [sentence-transformers](https://www.sbert.net), [PyTorch](https://pytorch.org), [huggingface_hub](https://github.com/huggingface/huggingface_hub) | Running the embedding models |
| [NumPy](https://numpy.org) | Vector arithmetic |
| [scikit-learn](https://scikit-learn.org) | The learned discovery score |
| [poppler](https://poppler.freedesktop.org) | `pdftoppm`, rendering pages as images for the equations pass |
| [uv](https://docs.astral.sh/uv/) | Installing and running zotwise |

## This site

Built with [Zensical](https://zensical.org) and the Material theme; diagrams drawn with
[Mermaid](https://mermaid.js.org).
