"""CMS monthly-dataset auto-downloader package.

A modular Streamlit application that schedules and performs automated
downloads of the newest monthly dataset published on a government webpage
(CMS by default, extensible to FDA/CDC/VA via the parser interface).
"""

from __future__ import annotations

__version__ = "1.0.0"
__all__ = ["config", "logger", "utils", "parser", "downloader", "scheduler"]
