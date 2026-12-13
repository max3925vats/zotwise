"""The content hash of every released skill version zotwise ships or can run, by tag.

The hash is skill_hash() over the skill's folder (PINNED and hidden files left out), so `zotwise doctor` can tell
an untouched pinned copy from an edited one without the lab's repositories. A test checks this table against the
folders under skill/, so a new pinned copy cannot land without its line here.
"""

from typing import Dict

PINNED_HASHES: Dict[str, str] = {
    "skill-v0.6.1": "9843d3d0226ff4cdf27b91aa8ad3c92da95e2c7c0fda16bd77752a7ee9c9038e",
    "consolidate-v0.2.1": "fb42098fab91550f297c8a649f25bb090320613759ee1b81840789dfabc5d62a",
    "paper-triage-v0.2.1": "67c0cebbb06ee57876e9af0203a355b8b359caa15e070c95d6c2eaf55486f2c0",
    "paper-triage-v0.3.0": "ff5593d40d1ef16d590a3f4825da9fd41afe6761b5f2d461eae7566a0c765deb",
    "summarize-concepts-v0.1.1": "c5924a794e88c696926b6de81030cc2c8f14b959fae5845d3e8679f83ed3caaf",
    "map-concepts-v0.1.0": "4ef836f3258fa1d1c30abd196447751279daed071d4af78cef9a63e165910f0a",
    "transcribe-equations-v0.1.0": "b52d10b8b6f5bd561b1360ca13d78cf26e4e4b4b4a70a3a991b9f0503a2a0a34",
    # Not pinned in this repository; shipped in the public export and run from the folders config.toml names.
    "ask-library-v0.1.3": "a2c92bf4f8aa7ef5cfe497f1e454b47f755902a0a9152d6b7e419a6fcb3c98f3",
    "md-paper-extract-v0.1.0": "f4a351c8de114e769928cc96babcc3d12c3dc239e632ae9bc96eafb662564603",
    "paper-extract-mixed-v0.1.0": "57f6308e21c5c84dfed1bdb29ddc5d75fee57906a9815c328ebbf5cc738238e2",
}

__all__ = ["PINNED_HASHES"]
