"""Background scheduling and job orchestration.

Wraps APScheduler's :class:`BackgroundScheduler` so the Streamlit UI never
blocks while waiting for a scheduled run. A single process-wide
:class:`AutomationManager` singleton owns the scheduler, the live status
string, and the most recent :class:`~cms_downloader.downloader.DownloadResult`.

The job pipeline is:
    discover newest dataset (parser) -> download + validate (downloader)
    -> persist history -> optional email notification.
"""

from __future__ import annotations

import smtplib
import threading
from datetime import datetime
from email.message import EmailMessage
from typing import Callable, Dict, List, Optional

from apscheduler.schedulers.background import BackgroundScheduler

from . import config
from .downloader import DownloadResult, Downloader
from .logger import setup_logger
from .parser import discover_latest
from .utils import append_history, load_history

logger = setup_logger()

#: Identifier used for the single scheduled download job.
JOB_ID = "cms_scheduled_download"

# Human-readable status constants (also surfaced in the UI).
STATUS_IDLE = "Idle"
STATUS_WAITING = "Waiting for scheduled time..."
STATUS_OPENING = "Opening webpage..."
STATUS_SEARCHING = "Searching latest dataset..."
STATUS_DOWNLOADING = "Downloading..."
STATUS_COMPLETED = "Completed successfully"
STATUS_SKIPPED = "Latest file already exists."
STATUS_ERROR = "Error occurred"


class AutomationManager:
    """Owns the background scheduler and shared run state.

    Thread-safe: the status and result are guarded by a lock because the
    scheduler runs the job on a worker thread while Streamlit reads state on
    the main thread.
    """

    def __init__(self) -> None:
        self._scheduler = BackgroundScheduler(daemon=True)
        self._lock = threading.Lock()
        self._status: str = STATUS_IDLE
        self._last_result: Optional[DownloadResult] = None
        self._scheduled_for: Optional[datetime] = None
        self._running = False

    # -- lifecycle --------------------------------------------------------- #

    def start(self) -> None:
        """Start the background scheduler if not already running."""
        if not self._scheduler.running:
            self._scheduler.start()
            logger.info("Background scheduler started.")

    def shutdown(self) -> None:
        """Stop the scheduler (used on app teardown)."""
        if self._scheduler.running:
            self._scheduler.shutdown(wait=False)

    # -- status accessors -------------------------------------------------- #

    def _set_status(self, status: str) -> None:
        with self._lock:
            self._status = status
        logger.info("Status: %s", status)

    @property
    def status(self) -> str:
        with self._lock:
            return self._status

    @property
    def last_result(self) -> Optional[DownloadResult]:
        with self._lock:
            return self._last_result

    @property
    def scheduled_for(self) -> Optional[datetime]:
        with self._lock:
            return self._scheduled_for

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._running

    def has_job(self) -> bool:
        """True if a scheduled download job is currently registered."""
        return self._scheduler.get_job(JOB_ID) is not None

    # -- scheduling -------------------------------------------------------- #

    def schedule_download(
        self,
        run_at: datetime,
        url: str,
        settings: config.Settings,
        parser_name: Optional[str] = None,
    ) -> None:
        """Schedule a one-off download at ``run_at`` (replacing any existing job).

        Args:
            run_at: Local datetime to fire the job.
            url: Target listing page.
            settings: Runtime settings snapshot.
            parser_name: Optional explicit parser name.
        """
        self.start()
        self._scheduler.add_job(
            self._job,
            trigger="date",
            run_date=run_at,
            id=JOB_ID,
            replace_existing=True,
            kwargs={"url": url, "settings": settings, "parser_name": parser_name},
            misfire_grace_time=3600,
        )
        with self._lock:
            self._scheduled_for = run_at
            self._status = STATUS_WAITING
        logger.info("Scheduled download for %s (URL: %s)", run_at, url)

    def cancel(self) -> None:
        """Cancel the pending scheduled job, if any."""
        if self.has_job():
            self._scheduler.remove_job(JOB_ID)
            logger.info("Cancelled scheduled download.")
        with self._lock:
            self._scheduled_for = None
            self._status = STATUS_IDLE

    def run_now(
        self,
        url: str,
        settings: config.Settings,
        parser_name: Optional[str] = None,
    ) -> None:
        """Trigger an immediate download on a background thread (non-blocking)."""
        self.start()
        thread = threading.Thread(
            target=self._job,
            kwargs={"url": url, "settings": settings, "parser_name": parser_name},
            daemon=True,
        )
        thread.start()
        logger.info("Manual download started for %s", url)

    # -- the job ----------------------------------------------------------- #

    def _job(
        self,
        url: str,
        settings: config.Settings,
        parser_name: Optional[str] = None,
    ) -> DownloadResult:
        """The actual work executed by the scheduler / manual trigger."""
        setup_logger(settings.log_level)
        with self._lock:
            self._running = True
        try:
            self._set_status(STATUS_OPENING)
            self._set_status(STATUS_SEARCHING)
            dataset = discover_latest(
                url,
                parser_name=parser_name,
                headless=settings.headless,
                browser_type=settings.browser_type,
                timeout=settings.timeout,
            )

            self._set_status(STATUS_DOWNLOADING)
            downloader = Downloader(settings)
            result = downloader.run(dataset)

            if result.status == "completed":
                self._set_status(STATUS_COMPLETED)
            elif result.status == "skipped":
                self._set_status(STATUS_SKIPPED)
            else:
                self._set_status(STATUS_ERROR)

            append_history(result.to_history())
            self._maybe_email(settings, result)

            with self._lock:
                self._last_result = result
            return result

        except Exception as exc:  # discovery-level failure
            logger.exception("Scheduled job failed: %s", exc)
            self._set_status(STATUS_ERROR)
            result = DownloadResult(
                status="error",
                message=f"Error occurred: {exc}",
                download_url=url,
            )
            append_history(result.to_history())
            with self._lock:
                self._last_result = result
            return result
        finally:
            with self._lock:
                self._running = False
                self._scheduled_for = None

    # -- notifications ----------------------------------------------------- #

    @staticmethod
    def _maybe_email(settings: config.Settings, result: DownloadResult) -> None:
        """Send an optional SMTP notification if configured."""
        if not settings.email_enabled:
            return
        if not (settings.smtp_host and settings.email_from and settings.email_to):
            logger.warning("Email enabled but SMTP settings incomplete; skipping.")
            return

        msg = EmailMessage()
        msg["Subject"] = f"[CMS Downloader] {result.status.title()} - {result.period}"
        msg["From"] = settings.email_from
        msg["To"] = settings.email_to
        body = (
            f"Status: {result.status}\n"
            f"Message: {result.message}\n"
            f"Period: {result.period}\n"
            f"File: {result.file_path}\n"
            f"Rows: {result.rows}  Columns: {result.columns}\n"
            f"Download URL: {result.download_url}\n"
            f"Duration: {result.duration_seconds:.2f}s\n"
        )
        msg.set_content(body)

        try:
            with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=30) as srv:
                if settings.smtp_use_tls:
                    srv.starttls()
                if settings.smtp_user:
                    srv.login(settings.smtp_user, settings.smtp_password)
                srv.send_message(msg)
            logger.info("Notification email sent to %s", settings.email_to)
        except Exception as exc:  # never fail the job because of email
            logger.error("Failed to send notification email: %s", exc)


# --------------------------------------------------------------------------- #
# Process-wide singleton
# --------------------------------------------------------------------------- #

_manager: Optional[AutomationManager] = None
_manager_lock = threading.Lock()


def get_manager() -> AutomationManager:
    """Return the process-wide :class:`AutomationManager` singleton.

    Using a module-level singleton keeps the scheduler alive across Streamlit
    reruns (which re-execute the script but not module-level imports).
    """
    global _manager
    with _manager_lock:
        if _manager is None:
            _manager = AutomationManager()
            _manager.start()
        return _manager


# --------------------------------------------------------------------------- #
# Dashboard metrics
# --------------------------------------------------------------------------- #


def compute_dashboard_metrics(history: Optional[List[Dict]] = None) -> Dict:
    """Aggregate history into dashboard metrics.

    Returns keys: ``total``, ``successes``, ``success_rate``,
    ``avg_duration``, ``last_time``, ``last_file``.
    """
    history = history if history is not None else load_history()
    total = len(history)
    completed = [h for h in history if h.get("status") == "completed"]
    successes = [h for h in history if h.get("status") in ("completed", "skipped")]

    durations = [
        float(h["duration_seconds"])
        for h in history
        if h.get("duration_seconds") is not None
    ]
    last = history[-1] if history else {}

    return {
        "total": total,
        "successes": len(successes),
        "completed": len(completed),
        "success_rate": (len(successes) / total * 100.0) if total else 0.0,
        "avg_duration": (sum(durations) / len(durations)) if durations else 0.0,
        "last_time": last.get("timestamp"),
        "last_file": last.get("filename"),
    }
