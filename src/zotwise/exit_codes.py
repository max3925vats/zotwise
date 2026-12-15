"""The exit codes every zotwise command uses, in one place.

The scheduled scripts, the auto runs and the Control app act on these numbers (a usage stop is waited out, a
held lock is a stop for now, an unreachable Zotero or `claude` asks for a login), so a command that picked its
own number for one of these would be misread by every one of them.
"""

EXIT_OK = 0            # finished, or nothing to do
EXIT_STOP = 1          # any other stop, or an error
EXIT_UNREACHABLE = 2   # Zotero or the `claude` command unreachable, or not signed in, or arguments refused
EXIT_LIMIT = 3         # a usage cap or a usage limit
EXIT_UNSET = 4         # the integrity-check thresholds are not set
EXIT_LOCK = 5          # a lock another process holds

__all__ = ["EXIT_OK", "EXIT_STOP", "EXIT_UNREACHABLE", "EXIT_LIMIT", "EXIT_UNSET", "EXIT_LOCK"]
