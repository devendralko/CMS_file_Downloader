"""Download, extraction, renaming and validation logic.

Given a resolved :class:`~cms_downloader.parser.Dataset`, this module:

1. Detects duplicates (skips if the month is already downloaded).
2. Downloads the file with ``requests`` (streamed, retried).
3. Extracts the CSV from a ZIP archive if necessary.
4. Renames the result to the canonical
   ``CMS_State_County_Enrollment_YYYY_MM.csv``.
5. Validates the CSV with pandas and returns row/column metadata + a preview.

``requests`` is used for the actual byte transfer (fast, no browser); Playwright
is reserved for page interaction in :mod:`~cms_downloader.parser`.
"""

from __future__ import annotations

import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

import pandas as pd
import requests

from . import config
from .logger import setup_logger
from .parser import Dataset
from .utils import (
    build_dataset_filename,
    ensure_directory,
    retry,
    sanitize_filename,
)

logger = setup_logger()


# --------------------------------------------------------------------------- #
# Result model
# --------------------------------------------------------------------------- #


@dataclass
class DownloadResult:
    """Outcome of a download attempt (also serialised into history).

    Attributes:
        status: ``"completed"``, ``"skipped"`` or ``"error"``.
        message: Human-readable status message.
        file_path: Path to the saved CSV, if any.
        period: ``YYYY-MM`` of the dataset.
        download_url: The URL that was fetched.
        rows / columns: Shape of the validated CSV.
        column_names: List of column headers.
        preview_records: First rows as list-of-dicts for UI display.
        duration_seconds: Wall-clock time for the whole operation.
    """

    status: str
    message: str
    file_path: Optional[Path] = None
    period: Optional[str] = None
    download_url: Optional[str] = None
    rows: Optional[int] = None
    columns: Optional[int] = None
    column_names: List[str] = field(default_factory=list)
    preview_records: List[dict] = field(default_factory=list)
    duration_seconds: float = 0.0

    @property
    def ok(self) -> bool:
        """True when the run finished without error (completed or skipped)."""
        return self.status in ("completed", "skipped")

    def to_history(self) -> dict:
        """Return a compact, JSON-safe dict for the history log."""
        from .utils import now_iso

        now = now_iso()
        date_part, _, time_part = now.partition("T")
        return {
            "timestamp": now,
            "date": date_part,
            "time": time_part,
            "period": self.period,
            "filename": self.file_path.name if self.file_path else None,
            "status": self.status,
            "message": self.message,
            "rows": self.rows,
            "columns": self.columns,
            "download_url": self.download_url,
            "duration_seconds": round(self.duration_seconds, 2),
        }


# --------------------------------------------------------------------------- #
# Downloader
# --------------------------------------------------------------------------- #


class Downloader:
    """Handles the download → extract → rename → validate pipeline."""

    def __init__(self, settings: config.Settings) -> None:
        self.settings = settings
        self.download_dir: Path = ensure_directory(Path(settings.download_dir))

    # -- public API -------------------------------------------------------- #

    def target_path(self, dataset: Dataset, ext: str = ".csv") -> Path:
        """Return the canonical destination path for ``dataset``."""
        filename = build_dataset_filename(dataset.year, dataset.month, ext=ext)
        return self.download_dir / filename

    def already_downloaded(self, dataset: Dataset) -> bool:
        """True if this month's CSV already exists and is non-empty."""
        path = self.target_path(dataset)
        return path.exists() and path.stat().st_size > 0

    def run(self, dataset: Dataset) -> DownloadResult:
        """Execute the full pipeline for ``dataset`` and return a result.

        Never raises: all failures are captured into a ``status="error"``
        :class:`DownloadResult` so the scheduler/UI can display them.
        """
        start = time.perf_counter()
        try:
            return self._run(dataset, start)
        except Exception as exc:  # last-resort guard
            logger.exception("Download pipeline failed: %s", exc)
            return DownloadResult(
                status="error",
                message=f"Error occurred: {exc}",
                period=dataset.period,
                download_url=dataset.download_url,
                duration_seconds=time.perf_counter() - start,
            )

    # -- internal steps ---------------------------------------------------- #

    def _run(self, dataset: Dataset, start: float) -> DownloadResult:
        if not dataset.download_url:
            raise ValueError("Dataset has no resolved download URL.")

        # 1. Duplicate detection / auto-update logic.
        if self.already_downloaded(dataset) and not self.settings.auto_overwrite:
            path = self.target_path(dataset)
            logger.info("Latest file already exists: %s", path.name)
            return DownloadResult(
                status="skipped",
                message="Latest file already exists.",
                file_path=path,
                period=dataset.period,
                download_url=dataset.download_url,
                duration_seconds=time.perf_counter() - start,
                **self._safe_validate(path),
            )

        # 2. Download to a temporary raw file.
        raw_path = self._download(dataset)

        # 3. Produce the final CSV (extract from zip if needed).
        csv_path = self._to_csv(raw_path, dataset)

        # 4. Validate.
        metrics = self._validate(csv_path)

        duration = time.perf_counter() - start
        logger.info(
            "Completed successfully: %s (%d rows, %d cols) in %.2fs",
            csv_path.name,
            metrics["rows"],
            metrics["columns"],
            duration,
        )
        return DownloadResult(
            status="completed",
            message="Completed successfully.",
            file_path=csv_path,
            period=dataset.period,
            download_url=dataset.download_url,
            duration_seconds=duration,
            **metrics,
        )

    @staticmethod
    def _filename_from_url(url: str) -> str:
        """Derive a safe local filename from a URL's last path segment."""
        tail = url.split("?")[0].rstrip("/").split("/")[-1] or "download"
        return sanitize_filename(tail)

    def _download(self, dataset: Dataset) -> Path:
        """Stream the file to disk with retries; return the raw file path."""
        url = dataset.download_url
        assert url is not None
        raw_name = self._filename_from_url(url)
        raw_path = self.download_dir / f"_raw_{dataset.period}_{raw_name}"

        @retry(
            attempts=self.settings.retries,
            backoff=self.settings.retry_backoff,
            exceptions=(requests.RequestException,),
        )
        def _do_download() -> Path:
            logger.info("Downloading: %s", url)
            with requests.get(
                url,
                headers={"User-Agent": config.USER_AGENT},
                stream=True,
                timeout=self.settings.timeout,
                allow_redirects=True,
            ) as resp:
                resp.raise_for_status()
                with raw_path.open("wb") as fh:
                    for chunk in resp.iter_content(
                        chunk_size=config.DOWNLOAD_CHUNK_SIZE
                    ):
                        if chunk:
                            fh.write(chunk)
            size = raw_path.stat().st_size
            if size == 0:
                raise requests.RequestException("Downloaded file is empty.")
            logger.info("Downloaded %d bytes to %s", size, raw_path.name)
            return raw_path

        return _do_download()

    def _to_csv(self, raw_path: Path, dataset: Dataset) -> Path:
        """Convert/extract the raw download into the canonical CSV path.

        Handles three cases: the file is already a CSV, it is an Excel file
        (converted to CSV), or it is a ZIP archive (the primary CSV is
        extracted). Raises ``ValueError`` if no usable CSV can be produced.
        """
        target = self.target_path(dataset, ext=".csv")
        suffix = raw_path.suffix.lower()

        if suffix == ".csv":
            raw_path.replace(target)
            return target

        if suffix in (".xlsx", ".xls"):
            logger.info("Converting Excel workbook to CSV.")
            frame = pd.read_excel(raw_path)
            frame.to_csv(target, index=False)
            raw_path.unlink(missing_ok=True)
            return target

        if suffix == ".zip":
            return self._extract_zip(raw_path, dataset, target)

        raise ValueError(f"Unsupported downloaded file type: {suffix}")

    def _extract_zip(self, raw_path: Path, dataset: Dataset, target: Path) -> Path:
        """Extract the primary CSV from a ZIP archive.

        The primary CSV is chosen as the largest ``.csv`` member (CMS ships an
        enrollment CSV plus a smaller contract-info CSV). All CSV members are
        extracted alongside the renamed primary file for completeness.
        """
        with zipfile.ZipFile(raw_path) as archive:
            members = [
                m
                for m in archive.namelist()
                if m.lower().endswith(".csv") and not m.endswith("/")
            ]
            if not members:
                raise ValueError("ZIP archive contains no CSV files.")

            # Largest CSV member = primary dataset.
            primary = max(members, key=lambda m: archive.getinfo(m).file_size)

            extract_dir = ensure_directory(self.download_dir / f"_extracted_{dataset.period}")
            for member in members:
                safe_name = sanitize_filename(Path(member).name)
                dest = extract_dir / safe_name
                with archive.open(member) as src, dest.open("wb") as out:
                    out.write(src.read())
                if member == primary:
                    # Copy primary to the canonical target path.
                    with archive.open(member) as src, target.open("wb") as out:
                        out.write(src.read())
                logger.info("Extracted %s", safe_name)

        raw_path.unlink(missing_ok=True)
        logger.info("Primary CSV saved as %s", target.name)
        return target

    # -- validation -------------------------------------------------------- #

    @staticmethod
    def _validate(path: Path) -> dict:
        """Validate a CSV and return metrics.

        Raises:
            ValueError / OSError: If the file is missing, empty, or unreadable.
        """
        if not path.exists():
            raise ValueError(f"Expected CSV not found: {path}")
        if path.stat().st_size == 0:
            raise ValueError(f"CSV file is empty: {path}")

        frame = pd.read_csv(path, dtype=str, keep_default_na=False, nrows=None)
        return {
            "rows": int(frame.shape[0]),
            "columns": int(frame.shape[1]),
            "column_names": [str(c) for c in frame.columns.tolist()],
            "preview_records": frame.head(10).to_dict(orient="records"),
        }

    def _safe_validate(self, path: Path) -> dict:
        """Validate but never raise (used for the skip path)."""
        try:
            return self._validate(path)
        except Exception as exc:  # pragma: no cover
            logger.warning("Could not validate existing file %s: %s", path, exc)
            return {
                "rows": None,
                "columns": None,
                "column_names": [],
                "preview_records": [],
            }
