"""Dispatcher channel adapters."""

from .fake import FakeChannel
from .github import GitHubChannel
from .sheet import AppsScriptChannel

__all__ = ["AppsScriptChannel", "FakeChannel", "GitHubChannel"]
