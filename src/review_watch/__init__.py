"""review-watch: Run reviews on incoming review requests unattended, as drafts you accept."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("review-watch")
except PackageNotFoundError:  # running from a source tree that was never installed
    __version__ = "0+unknown"
