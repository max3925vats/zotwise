# Known limitations

**Values read off figures are not checked.** A result whose evidence is a plot can be extracted but not verified
by code, since there is no text to match. Such rows are counted as "not verifiable by code" on the note's
`Checks:` line, never as passing.

**iCloud placeholders.** If your vault is in iCloud Drive and macOS has offloaded files to save space, a note may
exist only as a placeholder when zotwise reads it. Keep the vault folder downloaded ("Keep Downloaded" in Finder).

**Backups are your job.** zotwise writes into your vault and keeps its stores in `data/`. It never overwrites an
extraction record and never touches your Notes zone, but it does not back anything up. Use Time Machine or your own
backup for both the vault and the checkout's `data/` folder.

**macOS only.** The scheduled runs use launchd, the optional keys live in the macOS Keychain, and the scripts call
macOS tools (`caffeinate`, notifications, `open -a Zotero`). The core commands are Python and may work elsewhere,
but only macOS is supported.

**Refusals.** The model can decline some papers on safety grounds. Such a paper is listed as refused, not
extracted. Sending refused papers to another model is opt-in (`extract_refusal_models` and its siblings) and off by
default.

**A Claude subscription is assumed.** Every model step runs as Claude Code sessions. The Batch API routes are an
alternative, paid from API credits, and consolidate and the ask evaluation have no Batch API route.

**One library, one person.** Settings, thresholds and the learned discovery score are tuned to one person's
library. The integrity-check defaults were calibrated on one library; run `zotwise check calibrate` on yours.

**Zotero must be running** for any command that reads the library. The scheduled runs open it, but a command typed
by hand stops with exit code 2 if it is closed.
