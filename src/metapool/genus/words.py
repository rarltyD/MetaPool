"""What MetaGenus says: English in the code and in the record, the window's language on the screen and in the report
(core/words.py)."""

from __future__ import annotations

from metapool.core.words import Percent, SaidError, Text, joined, number  # noqa: F401 (the package's own take them from here)


class GenusError(SaidError):
    """An analysis or a reference that cannot be; the message is for the user."""
