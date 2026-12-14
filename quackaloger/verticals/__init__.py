"""Built-in verticals. Importing this package registers them.

To add one (movies, tv, ebooks ...): create ``quackaloger/verticals/<name>/``
implementing :class:`quackaloger.core.verticals.Vertical` and import it here.
"""

from quackaloger.verticals import audiobooks, comics  # noqa: F401
