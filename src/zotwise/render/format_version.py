"""The render format version.

The render fingerprint covers this number, so raising it makes the next ingest run, and `zotwise all`'s
database fingerprint, treat every note and hub as owed a re-render. Raise it by one in the same commit
as any change to what notes or hubs contain: a new or changed section, label, link, frontmatter key,
escaping rule, filename rule or hub table column. Do not raise it for changes that leave every rendered
byte as it was (refactors, speed, logging, error messages).
"""

RENDER_FORMAT_VERSION = 14
