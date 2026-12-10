# Third-party software

zotwise's code and skills are MIT licensed (see LICENSE). It depends on the packages below at run time,
each under its own licence. Versions are the ones pinned in `uv.lock`; licences are read from each installed
package's metadata.

| Package | Version | Licence | Project |
|---|---|---|---|
| ruamel.yaml | 0.19.1 | MIT | https://sourceforge.net/p/ruamel-yaml/ |
| adapters | 1.3.0 | Apache-2.0 | https://github.com/adapter-hub/adapters |
| huggingface-hub | 0.36.2 | Apache-2.0 | https://github.com/huggingface/huggingface_hub |
| numpy | 2.4.6 | BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0 | https://numpy.org |
| sentence-transformers | 5.7.0 | Apache-2.0 | https://www.sbert.net |
| torch | 2.14.1 | Apache-2.0 AND Apache-2.0 WITH LLVM-exception AND BSD-2-Clause AND BSD-3-Clause AND BSL-1.0 AND MIT | https://pytorch.org |
| transformers | 4.57.6 | Apache-2.0 | https://github.com/huggingface/transformers |
| pypdf | 6.21.4 | BSD-3-Clause | https://github.com/py-pdf/pypdf |
| mcp | 2.3.0 | MIT | https://modelcontextprotocol.io |
| anthropic | 2.12.0 | Apache-2.0 | https://github.com/anthropics/anthropic-sdk-python |
| scikit-learn | 1.9.1 | BSD-3-Clause | https://scikit-learn.org |
| findpapers | 0.6.7, commit 3b42b66 | MIT | https://github.com/jonatasgrosman/findpapers |
| rapidfuzz | 3.14.6 | MIT | https://github.com/rapidfuzz/RapidFuzz |
| fonttools | 4.69.1 | MIT | https://github.com/fonttools/fonttools |

Every licence above allows use from MIT-licensed code. Among the packages these pull in, certifi and part of tqdm
are under the Mozilla Public License 2.0, which applies file by file to their own source and allows use, unmodified,
from code under any licence.

## Models

The related-works step downloads an embedding model from Hugging Face on first use (by default
`allenai/specter2_base` with its proximity adapter); the model's own licence is on its model card. Models are not
part of this repository.

## Services

zotwise queries Crossref, OpenAlex, Europe PMC, Semantic Scholar, arXiv and PubMed (through findpapers), Hugging
Face and the Anthropic API under each service's own terms of use, and reads Zotero only through its local API.
