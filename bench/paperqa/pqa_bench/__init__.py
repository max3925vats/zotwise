"""PaperQA2 over the extracted papers, run as a subprocess of zotwise: one job file in, one result file out.

zotwise writes the job (paths, models, prices, the dollars this attempt may spend) and reads the result. Nothing
here reads zotwise's config, the Keychain or the corpus: the API key arrives in the environment only, and the
PDFs and the manifest are already in place when the runner starts.
"""
