"""Quackaloger: build tidy, hard-linked media libraries from messy download folders."""

import os
from datetime import datetime

__version__ = "2.0.0"

#: Set by the Docker build (see Dockerfile and .github/workflows/ci.yml). Empty when run from source.
COMMIT = os.environ.get("QUACK_COMMIT", "").strip()[:7]
BUILD_DATE = os.environ.get("QUACK_BUILD_DATE", "").strip()


def build_info() -> dict[str, str]:
    """Version, short commit and build time (ISO, UTC), plus a one-line label for the UI."""
    built = ""
    if BUILD_DATE:
        try:
            built = datetime.fromisoformat(BUILD_DATE.replace("Z", "+00:00")).strftime("%b %d %Y %H:%M UTC")
        except ValueError:
            built = BUILD_DATE
    label = " · ".join(x for x in (f"v{__version__}", COMMIT, built) if x)
    return {"version": __version__, "commit": COMMIT, "built": BUILD_DATE, "label": label}
