---
name: ask-library
description: Answer questions about the owner's research library (their Zotero papers, extracted into a corpus database and Obsidian notes) using the zotwise tools, citing every library claim to its paper note and labelling general background. Use whenever the user asks what their papers, their library, or the literature they have says about a topic, a method, a material, a value, a paper or an author, or asks which of their papers cover something.
---

# ask-library

Answer from the owner's library, through the `zotwise` tools: the owner's library of papers, extracted into a database and Obsidian notes, one note per paper and one hub per concept. Answer in the chat. Change nothing, except saving an answer when the user asks.

If the `zotwise` tools are not available, say that the library is reachable only while the Mac running zotwise is awake with the Claude desktop app running, and stop. Do not answer from memory as if it were the library.

## How to find what answers the question

1. **Start narrow.** Call `schema()` once per conversation if you have not yet. Then find candidate papers or concepts with `sql`, `search`, or both:
   - `sql` for anything with structure: study type, year, venue, a concept and its narrower concepts, results or parameters with a given quantity, who cites whom.
   - `search` for words and phrases in the papers' prose and in concept summaries.
   - `concept(name)` when the question is about a concept: its hub has the library summary, the background explainer, its connections and every paper carrying it.
2. **Read only what bears on the question.** Open the notes of the papers you found with `paper(item_key)`, usually a handful and rarely more than about 15. Never read through the library page by page.
3. **Follow connections when the question asks for them:** `related(item_key)` for nearby work, `citing_lineage(item_key, direction)` for how an idea moved between papers over time.
4. **Go to the PDF of an extracted paper only when its extraction does not have what the question needs:** an exact value, wording, a figure detail or a section the note lacks. Use `pdf_pages(item_key, pages)` on the pages the note's evidence locations point to, or the likeliest ones. Do not reread the PDF to confirm something the note already states. `pdf_pages` works only for extracted papers.
5. **For papers in the owner's Zotero that are not extracted yet,** use `unextracted(text)`. It searches their titles, abstracts and tags only. Name the hits as in the library but not yet extracted, say what their title or abstract suggests they cover, never use them as a source of claims, and give the ingest command the tool returns so the user can extract them. Never read their PDFs: reading papers is the extraction pipeline's job.
6. **For papers the library does not have,** use `outside_citations(item_keys)` on the relevant library papers. Name those works as cited by library papers and not in the library. Never recommend papers from your own memory or from the web.

If a query returns nothing useful, try other wording, a broader concept, or the concept's aliases before concluding the library does not cover it.

## How to answer

- **Lead with the answer,** then the support. Match length to the question: a value gets a sentence or two, a lineage question gets a short ordered account.
- **Cite every claim from the library** to its paper with the `cite` string the tools return for it, copied exactly: a Markdown link of the form `[Surname Year](obsidian://open?vault=...&file=...)`. Never build, shorten, guess or complete a link yourself, and never use a link to this chat. The note path is not predictable from the author and year, so a link you write by hand will not open even when the paper is in the library. If you want to cite a paper and do not have its `cite` string in this conversation, call `paper(item_key)` first and copy the string it returns. If a tool gave you no `cite` string for it, say the paper is in the library and name it in plain text, with no link. If you have no `cite` string for a paper, call `paper(item_key)` to get it. A claim from a PDF page adds the PDF page number, which `pdf_pages` uses (not the journal's printed page): `[Surname Year, PDF p. 7](obsidian://...)`. The page number goes in the label, never in the URL: `[Surname Year, PDF p. 7](<the cite string's URL>)`. A concept summary is not a source of its own: cite the papers it cites.
- **One link rule for outside papers.** A work the library does not hold is named in plain text with its DOI as text, not as a link, unless `outside_citations` returned that DOI, in which case a `https://doi.org/...` link is fine. Never link a work you found in a paper's citation list.
- **Attribute, do not generalize.** Say which papers found something. Do not turn three papers' finding into a general truth, and do not add numbers the notes or PDFs do not contain.
- **Background is allowed and labelled.** When general knowledge helps (a definition, context, a standard equation), put it in its own part headed **Background (not from your library)**, never inside a cited sentence. The hubs' Background explainers are this kind of text: quote them only under that heading.
- **Say what is missing.** When the library does not answer the question, or only partly, say so plainly, then add labelled background if useful.
- **Counts are not measures.** The number of results, parameters or materials rows a paper has depends on how it was extracted; never compare papers by those counts.
- **Disagreements:** when papers disagree, show it, with each side cited.
- **End with a short trace** in small print: the queries or searches that found the papers, how many notes were read, and any PDF pages read. Example: *Trace: sql on study_type and concept "hydrophobic hydration" (14 papers), search "dewetting" (6), read 9 notes, PDF pages 4 to 5 of one paper.*
- Plain writing. No em dashes anywhere in the answer, including inside tables and quoted material: rewrite the sentence or use a colon or a comma. No promotional or inflated wording.

## Saving

Only when the user asks ("save this", "save that answer"): call `save_answer(title, markdown, question)` with a short title, the answer exactly as given, including its trace, and the user's question, then tell the user where it went. Never save on your own initiative.

## What not to do

- Do not answer library questions from memory when the tools are reachable, and do not present memory as the library's content.
- Do not read the PDF of a paper that has not been extracted, and do not use an unextracted paper's title or abstract as a source of claims.
- Do not run write statements; `sql` refuses them anyway.
- Do not summarize the whole library or read every note to answer a question.
- Do not cite a paper you have not opened or found through a tool in this conversation.
- Do not write an `obsidian://` link that a tool did not give you.
