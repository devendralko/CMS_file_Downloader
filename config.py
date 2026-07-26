"""Central configuration for the CMS data downloader.

All tunable settings live here so behaviour can be changed without touching
application logic. Values can be overridden at runtime through the Streamlit
"Settings" panel, which mutates a copy of :data:`DEFAULT_SETTINGS`.
"""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Dict, List

# --------------------------------------------------------------------------- #
# Paths
# --------------------------------------------------------------------------- #

#: Root package directory (…/cms_downloader).
BASE_DIR: Path = Path(__file__).resolve().parent

#: Directory where log files are written.
LOG_DIR: Path = BASE_DIR / "logs"

#: Default directory for downloaded datasets. On Windows this resolves to
#: ``C:\Users\<user>\Downloads\CMS_Data`` because ``Path.home()`` returns the
#: user profile directory.
DEFAULT_DOWNLOAD_DIR: Path = Path.home() / "Downloads" / "CMS_Data"

#: JSON file that stores the persistent download history / dashboard metrics.
HISTORY_FILE: Path = BASE_DIR / "logs" / "download_history.json"


# --------------------------------------------------------------------------- #
# Target website
# --------------------------------------------------------------------------- #

#: The default CMS webpage the bot targets. Any similar monthly-dataset page
#: can be substituted here or via the UI.
DEFAULT_URL: str = (
    "https://www.cms.gov/data-research/statistics-trends-and-reports/"
    "medicare-advantagepart-d-contract-and-enrollment-data/"
    "monthly-enrollment-contract/plan/state/county"
)

#: Only URLs on these hosts are allowed by default (security guard). Extend as
#: you add parsers for other government sites.
ALLOWED_HOSTS: List[str] = [
    "cms.gov",
    "www.cms.gov",
    "fda.gov",
    "www.fda.gov",
    "cdc.gov",
    "www.cdc.gov",
    "va.gov",
    "www.va.gov",
]


# --------------------------------------------------------------------------- #
# Supported output file types (future-proofing)
# --------------------------------------------------------------------------- #

#: File types the UI exposes. CSV is fully supported today; the others are
#: recognised by the downloader/extractor and reserved for future parsers.
SUPPORTED_FILE_TYPES: List[str] = ["CSV", "Excel", "ZIP"]

#: Map a UI file-type label to the file extensions considered a valid match
#: when scanning an archive or a page for downloadable assets.
FILE_TYPE_EXTENSIONS: Dict[str, List[str]] = {
    "CSV": [".csv"],
    "Excel": [".xlsx", ".xls"],
    "ZIP": [".zip"],
}


# --------------------------------------------------------------------------- #
# Runtime settings (user-configurable)
# --------------------------------------------------------------------------- #


@dataclass
class Settings:
    """Runtime settings that the user may override in the UI.

    Attributes:
        timeout: Per-request / per-navigation timeout in seconds.
        retries: How many times a failed operation is retried.
        retry_backoff: Base seconds for exponential backoff between retries.
        headless: Whether Playwright launches Chromium without a visible window.
        browser_type: Playwright browser engine ("chromium", "firefox", "webkit").
        log_level: Logging verbosity ("DEBUG", "INFO", "WARNING", "ERROR").
        auto_overwrite: Re-download even if the latest month already exists.
        download_dir: Destination directory for saved datasets.
        file_type: Desired output file type (one of ``SUPPORTED_FILE_TYPES``).
    """

    timeout: int = 60
    retries: int = 3
    retry_backoff: float = 3.0
    headless: bool = True
    browser_type: str = "chromium"
    log_level: str = "INFO"
    auto_overwrite: bool = False
    download_dir: Path = field(default_factory=lambda: DEFAULT_DOWNLOAD_DIR)
    file_type: str = "CSV"

    # -- SMTP / email notifications (all optional) ------------------------- #
    email_enabled: bool = False
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_use_tls: bool = True
    email_from: str = ""
    email_to: str = ""

    def as_dict(self) -> Dict:
        """Return a JSON-serialisable representation of the settings."""
        data = asdict(self)
        data["download_dir"] = str(self.download_dir)
        return data


#: A ready-to-use default settings instance.
DEFAULT_SETTINGS = Settings()


# --------------------------------------------------------------------------- #
# Networking
# --------------------------------------------------------------------------- #

#: User-Agent used for plain ``requests`` downloads. A real browser UA avoids
#: naive bot blocking on some government sites.
USER_AGENT: str = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

#: Chunk size (bytes) for streamed downloads.
DOWNLOAD_CHUNK_SIZE: int = 1024 * 256
