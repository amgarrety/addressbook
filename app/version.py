"""Which build is running. The image build sets these (see .github/workflows/image.yml); a local run shows 'dev'."""
import os
from datetime import datetime

BUILD = os.environ.get("APP_BUILD", "")          # GitHub Actions run number: goes up with every published image
COMMIT = os.environ.get("APP_COMMIT", "")[:7]    # the git commit it was built from
BUILT = os.environ.get("APP_BUILT", "")          # ISO time of the build, UTC


def label() -> str:
    """Short form for the page footer: 'Version 61'."""
    return f"Version {BUILD}" if BUILD else "Development version"


def detail() -> str:
    """Long form: 'Version 61 · built Dec 6, 2026 · commit f7b5766'."""
    parts = [label()]
    try:
        parts.append("built " + datetime.fromisoformat(BUILT.replace("Z", "+00:00")).strftime("%b %-d, %Y"))
    except ValueError:
        pass
    if COMMIT:
        parts.append(f"commit {COMMIT}")
    return " · ".join(parts)
