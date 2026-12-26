"""Test doubles of Skynet (the agents API of the contract). Not imported by the навес."""

from __future__ import annotations

from .mock_skynet import MAX_CAPTION, MAX_FILE, MAX_PAGE, MAX_TEXT, MockSkynet, parse_multipart

__all__ = ["MAX_CAPTION", "MAX_FILE", "MAX_PAGE", "MAX_TEXT", "MockSkynet", "parse_multipart"]
