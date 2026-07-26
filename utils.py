"""Reusable helpers: URL validation, filename sanitisation, month parsing,
retry logic and history persistence.

Keeping these here avoids duplicated logic across the parser, downloader and
scheduler modules.
"""

from __future__ import annotations

import functools
import json
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple, TypeVar
from urllib.parse import urlparse

from . import config
from .logger import setup_logger

logger = setup_logger()

T = TypeVar("T")

# --------------------------------------------------------------------------- #
# Month handling
# --------------------------------------------------------------------------- #

#: Full month name -> zero-padded month number.
MONTHS: Dict[str, str] = {
    "january": "01",
    "february": "02",
    "march": "03",
    "april": "04",
    "may": "05",
    "june": "06",
    "july": "07",
    "august": "08",
    "september": "09",
    "october": "10",
    "november": "11",
    "december": "12",
}

#: Reverse map: "07" -> "july".
MONTH_NUM_TO_NAME: Dict[str, str] = {v: k for k, v in MONTHS.items()}

# Matches "2026-06", "2026_06" or "2026/06".
_YYYY_MM_RE = re.compile(r"(20\d{2})[-_/](0[1-9]|1[0-2])")
# Matches "june 2026" / "june-2026".
_MONTH_NAME_RE = re.compile(
    r"(" + "|".join(MONTHS.keys()) + r")[\s\-_]+(20\d{2})", re.IGNORECASE
)


def parse_year_month(text: str) -> Optional[Tuple[int, int]]:
    """Extract a ``(year, month)`` tuple from an arbitrary string.

    Recognises both numeric (``2026-06``) and named (``June 2026``) forms.

    Args:
        text: Any string that may embed a date, e.g. a URL or link label.

    Returns:
        ``(year, month)`` if found, otherwise ``None``.
    """
    if not text:
        return None

    match = _YYYY_MM_RE.search(text)
    if match:
        return int(match.group(1)), int(match.group(2))

    named = _MONTH_NAME_RE.search(text)
    if named:
        month = int(MONTHS[named.group(1).lower()])
        return int(named.group(2)), month

    return None


def year_month_sort_key(text: str) -> Tuple[int, int]:
    """Sort key that ranks newer year/month strings higher.

    Strings with no detectable date sort to the bottom (``(0, 0)``).
    """
    parsed = parse_year_month(text)
    return parsed if parsed is not None else (0, 0)


# --------------------------------------------------------------------------- #
# URL & filename safety
# --------------------------------------------------------------------------- #


def validate_url(url: str, allowed_hosts: Optional[List[str]] = None) -> str:
    """Validate a URL and return it normalised.

    Args:
        url: The candidate URL.
        allowed_hosts: Optional allow-list of hostnames. Defaults to
            :data:`config.ALLOWED_HOSTS`. Pass an empty list to allow any host.

    Returns:
        The stripped URL.

    Raises:
        ValueError: If the URL is malformed, not http(s), or the host is not
            in the allow-list.
    """
    if not url or not isinstance(url, str):
        raise ValueError("URL must be a non-empty string.")

    url = url.strip()
    parsed = urlparse(url)

    if parsed.scheme not in ("http", "https"):
        raise ValueError("URL must start with http:// or https://")
    if not parsed.netloc:
        raise ValueError("URL is missing a hostname.")

    hosts = config.ALLOWED_HOSTS if allowed_hosts is None else allowed_hosts
    if hosts:
        host = parsed.netloc.lower().split(":")[0]
        if not any(host == h or host.endswith("." + h) for h in hosts):
            raise ValueError(
                f"Host '{host}' is not in the allow-list. "
                "Add it to config.ALLOWED_HOSTS to proceed."
            )
    return url


def sanitize_filename(name: str) -> str:
    """Return a filesystem-safe version of ``name``.

    Strips directory separators and characters illegal on Windows, collapses
    whitespace, and trims to a sane length.
    """
    name = name.strip().replace("\\", "_").replace("/", "_")
    name = re.sub(r'[<>:"|?*\x00-\x1f]', "_", name)
    name = re.sub(r"\s+", "_", name)
    name = name.strip("._")
    return name[:200] or "download"


def build_dataset_filename(
    year: int, month: int, prefix: str = "CMS_State_County_Enrollment", ext: str = ".csv"
) -> str:
    """Build the canonical dataset filename, e.g.
    ``CMS_State_County_Enrollment_2026_07.csv``.
    """
    return sanitize_filename(f"{prefix}_{year:04d}_{month:02d}") + ext


def ensure_directory(path: Path) -> Path:
    """Create ``path`` (and parents) if missing and return it."""
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    return path


# --------------------------------------------------------------------------- #
# Retry decorator
# --------------------------------------------------------------------------- #


def retry(
    attempts: int = 3,
    backoff: float = 3.0,
    exceptions: Tuple[type[BaseException], ...] = (Exception,),
) -> Callable[[Callable[..., T]], Callable[..., T]]:
    """Decorator that retries a function with exponential backoff.

    Args:
        attempts: Maximum number of tries (>= 1).
        backoff: Base seconds; wait is ``backoff * 2**(try_index)``.
        exceptions: Exception types that trigger a retry.

    Returns:
        A decorator.
    """

    def decorator(func: Callable[..., T]) -> Callable[..., T]:
        @functools.wraps(func)
        def wrapper(*args, **kwargs) -> T:
            last_exc: Optional[BaseException] = None
            for index in range(max(1, attempts)):
                try:
                    return func(*args, **kwargs)
                except exceptions as exc:  # type: ignore[misc]
                    last_exc = exc
                    wait = backoff * (2 ** index)
                    logger.warning(
                        "Attempt %d/%d for %s failed: %s. Retrying in %.1fs.",
                        index + 1,
                        attempts,
                        func.__name__,
                        exc,
                        wait,
                    )
                    if index < attempts - 1:
                        time.sleep(wait)
            logger.error("All %d attempts for %s failed.", attempts, func.__name__)
            assert last_exc is not None
            raise last_exc

        return wrapper

    return decorator


# --------------------------------------------------------------------------- #
# Download-history persistence
# --------------------------------------------------------------------------- #


def load_history(path: Path = config.HISTORY_FILE) -> List[Dict]:
    """Load the download-history list from JSON, returning ``[]`` if absent."""
    path = Path(path)
    if not path.exists():
        return []
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, list) else []
    except (json.JSONDecodeError, OSError) as exc:
        logger.error("Could not read history file %s: %s", path, exc)
        return []


def append_history(entry: Dict, path: Path = config.HISTORY_FILE) -> None:
    """Append one record to the history file (creating it if needed)."""
    path = Path(path)
    ensure_directory(path.parent)
    history = load_history(path)
    history.append(entry)
    try:
        with path.open("w", encoding="utf-8") as fh:
            json.dump(history, fh, indent=2, default=str)
    except OSError as exc:
        logger.error("Could not write history file %s: %s", path, exc)


def now_iso() -> str:
    """Return the current local time as an ISO-8601 string (seconds precision)."""
    return datetime.now().replace(microsecond=0).isoformat()
