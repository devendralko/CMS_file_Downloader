"""Streamlit front-end for the CMS monthly-dataset auto-downloader.

Run with::

    streamlit run cms_downloader/app.py

The UI exposes: website URL, schedule (date/time), download folder, file type,
start/cancel/manual-download controls, a live status line and log window, a
dashboard, the validated-CSV preview, download history and a settings panel.

The heavy lifting lives in the package modules; this file is presentation and
wiring only.
"""

from __future__ import annotations

import sys
import time
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path

# Make the parent directory importable so `from cms_downloader import ...`
# works whether Streamlit is launched from the project root or this folder.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pandas as pd  # noqa: E402
import streamlit as st  # noqa: E402

from cms_downloader import config  # noqa: E402
from cms_downloader.logger import clear_log_lines, get_log_lines, setup_logger  # noqa: E402
from cms_downloader.scheduler import (  # noqa: E402
    STATUS_COMPLETED,
    STATUS_ERROR,
    STATUS_SKIPPED,
    compute_dashboard_metrics,
    get_manager,
)
from cms_downloader.utils import ensure_directory, load_history, validate_url  # noqa: E402

# --------------------------------------------------------------------------- #
# Page setup
# --------------------------------------------------------------------------- #

st.set_page_config(
    page_title="CMS Data Auto-Downloader",
    page_icon="📥",
    layout="wide",
)

setup_logger()
manager = get_manager()


# --------------------------------------------------------------------------- #
# Sidebar: settings
# --------------------------------------------------------------------------- #


def build_settings_from_sidebar() -> config.Settings:
    """Render the settings sidebar and return a populated Settings object."""
    st.sidebar.header("⚙️ Settings")

    with st.sidebar.expander("Automation", expanded=True):
        retries = st.number_input("Retry count", 1, 10, config.DEFAULT_SETTINGS.retries)
        timeout = st.number_input(
            "Timeout (seconds)", 10, 600, config.DEFAULT_SETTINGS.timeout, step=10
        )
        headless = st.checkbox("Headless browser", value=config.DEFAULT_SETTINGS.headless)
        browser_type = st.selectbox(
            "Browser engine", ["chromium", "firefox", "webkit"], index=0
        )
        log_level = st.selectbox(
            "Log level", ["DEBUG", "INFO", "WARNING", "ERROR"], index=1
        )
        auto_overwrite = st.checkbox(
            "Auto-overwrite existing file", value=config.DEFAULT_SETTINGS.auto_overwrite
        )

    with st.sidebar.expander("Email notifications (optional)", expanded=False):
        email_enabled = st.checkbox("Enable email notifications", value=False)
        smtp_host = st.text_input("SMTP host", value="")
        smtp_port = st.number_input("SMTP port", 1, 65535, 587)
        smtp_user = st.text_input("SMTP username", value="")
        smtp_password = st.text_input("SMTP password", value="", type="password")
        smtp_use_tls = st.checkbox("Use TLS", value=True)
        email_from = st.text_input("From address", value="")
        email_to = st.text_input("To address", value="")

    st.sidebar.divider()
    auto_refresh = st.sidebar.checkbox(
        "Auto-refresh status/logs", value=True,
        help="Refresh the page every few seconds while a job is active.",
    )
    st.session_state["auto_refresh"] = auto_refresh

    settings = config.Settings(
        timeout=int(timeout),
        retries=int(retries),
        headless=bool(headless),
        browser_type=str(browser_type),
        log_level=str(log_level),
        auto_overwrite=bool(auto_overwrite),
        download_dir=Path(st.session_state.get("download_dir", str(config.DEFAULT_DOWNLOAD_DIR))),
        file_type=st.session_state.get("file_type", "CSV"),
        email_enabled=bool(email_enabled),
        smtp_host=smtp_host,
        smtp_port=int(smtp_port),
        smtp_user=smtp_user,
        smtp_password=smtp_password,
        smtp_use_tls=bool(smtp_use_tls),
        email_from=email_from,
        email_to=email_to,
    )
    setup_logger(settings.log_level)
    return settings


# --------------------------------------------------------------------------- #
# Main sections
# --------------------------------------------------------------------------- #


def section_website() -> str:
    """Section 1 - website URL input."""
    st.subheader("1. Website")
    url = st.text_input(
        "Website URL",
        value=config.DEFAULT_URL,
        help="Any similar monthly-dataset page can be used by changing this URL.",
    )
    return url.strip()


def section_schedule() -> datetime:
    """Section 2 - schedule date & time; returns the combined datetime."""
    st.subheader("2. Schedule")
    default_dt = datetime.now() + timedelta(minutes=5)
    col1, col2 = st.columns(2)
    with col1:
        sched_date: date = st.date_input("Date", value=default_dt.date())
    with col2:
        sched_time: dtime = st.time_input("Time", value=default_dt.time().replace(second=0, microsecond=0))
    run_at = datetime.combine(sched_date, sched_time)
    st.caption(f"📅 Scheduled for: **{run_at:%A, %d %B %Y at %H:%M}**")
    return run_at


def section_download_folder() -> Path:
    """Section 3 - download folder chooser; creates it if missing."""
    st.subheader("3. Download Folder")
    folder = st.text_input(
        "Destination folder",
        value=st.session_state.get("download_dir", str(config.DEFAULT_DOWNLOAD_DIR)),
    )
    st.session_state["download_dir"] = folder
    path = Path(folder).expanduser()
    try:
        ensure_directory(path)
        st.caption(f"📁 Saving to: `{path}`")
    except OSError as exc:
        st.error(f"Cannot create folder: {exc}")
    return path


def section_file_type() -> str:
    """Section 4 - output file type dropdown (future-proofed)."""
    st.subheader("4. File Type")
    file_type = st.selectbox(
        "Output file type",
        config.SUPPORTED_FILE_TYPES,
        index=0,
        help="CSV is fully supported today. Excel/ZIP are reserved for future parsers.",
    )
    st.session_state["file_type"] = file_type
    return file_type


def section_controls(url: str, run_at: datetime, settings: config.Settings) -> None:
    """Section 5 - Start / Manual / Cancel controls."""
    st.subheader("5. Start Automation")
    col1, col2, col3 = st.columns([2, 2, 1])

    with col1:
        start = st.button("🚀 Start Scheduled Download", type="primary", use_container_width=True)
    with col2:
        run_now = st.button("⬇️ Download Now", use_container_width=True)
    with col3:
        cancel = st.button("✖ Cancel", use_container_width=True)

    if start:
        try:
            validate_url(url)
        except ValueError as exc:
            st.error(f"Invalid URL: {exc}")
            return
        if run_at <= datetime.now():
            st.warning("Scheduled time is in the past. Running now instead.")
            manager.run_now(url, settings)
        else:
            manager.schedule_download(run_at, url, settings)
            st.success(f"Scheduled for {run_at:%Y-%m-%d %H:%M}.")

    if run_now:
        try:
            validate_url(url)
        except ValueError as exc:
            st.error(f"Invalid URL: {exc}")
            return
        manager.run_now(url, settings)
        st.success("Manual download started.")

    if cancel:
        manager.cancel()
        st.info("Scheduled download cancelled.")


def section_status() -> None:
    """Section 6 - current status line."""
    st.subheader("6. Status")
    status = manager.status
    scheduled_for = manager.scheduled_for

    if status == STATUS_COMPLETED:
        st.success(f"✅ {status}")
    elif status == STATUS_SKIPPED:
        st.info(f"ℹ️ {status}")
    elif status == STATUS_ERROR:
        st.error(f"❌ {status}")
    elif manager.is_running:
        st.warning(f"⏳ {status}")
    else:
        st.info(f"• {status}")

    if scheduled_for:
        remaining = scheduled_for - datetime.now()
        if remaining.total_seconds() > 0:
            mins = int(remaining.total_seconds() // 60)
            secs = int(remaining.total_seconds() % 60)
            st.caption(f"⏰ Fires in ~{mins}m {secs}s (at {scheduled_for:%H:%M}).")


def section_logs() -> None:
    """Section 7 - live scrolling log window."""
    st.subheader("7. Logs")
    lines = get_log_lines()
    log_text = "\n".join(lines[-400:]) if lines else "No log output yet."
    st.code(log_text, language="log")
    if st.button("Clear logs"):
        clear_log_lines()
        st.rerun()


# --------------------------------------------------------------------------- #
# Dashboard, result preview and history
# --------------------------------------------------------------------------- #


def render_dashboard() -> None:
    """Bonus - dashboard metrics."""
    st.subheader("📊 Dashboard")
    metrics = compute_dashboard_metrics()
    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("Total downloads", metrics["total"])
    c2.metric("Success rate", f"{metrics['success_rate']:.0f}%")
    c3.metric("Avg duration", f"{metrics['avg_duration']:.1f}s")
    last_time = metrics["last_time"] or "—"
    if isinstance(last_time, str) and "T" in last_time:
        last_time = last_time.replace("T", " ")
    c4.metric("Last download", last_time)
    c5.metric("Latest file", metrics["last_file"] or "—")


def render_result_preview() -> None:
    """Show the validated CSV metadata + first 10 rows from the last run."""
    result = manager.last_result
    if result is None:
        return

    st.subheader("📄 Latest Result")
    if result.status == "error":
        st.error(result.message)
        return

    st.write(result.message)
    if result.file_path:
        st.caption(f"File: `{result.file_path}`")

    if result.rows is not None:
        c1, c2 = st.columns(2)
        c1.metric("Rows", f"{result.rows:,}")
        c2.metric("Columns", result.columns)
        with st.expander("Column names", expanded=False):
            st.write(result.column_names)
        if result.preview_records:
            st.caption("Preview (first 10 rows):")
            st.dataframe(pd.DataFrame(result.preview_records), use_container_width=True)


def render_history() -> None:
    """Bonus - download history table."""
    st.subheader("🕑 Download History")
    history = load_history()
    if not history:
        st.caption("No downloads yet.")
        return
    frame = pd.DataFrame(history)
    preferred = [
        "date", "time", "period", "filename", "status",
        "rows", "columns", "duration_seconds", "message",
    ]
    cols = [c for c in preferred if c in frame.columns]
    st.dataframe(frame[cols].iloc[::-1], use_container_width=True, hide_index=True)


# --------------------------------------------------------------------------- #
# App layout
# --------------------------------------------------------------------------- #


def main() -> None:
    st.title("📥 CMS Data Auto-Downloader")
    st.caption(
        "Automatically download the newest monthly dataset from CMS "
        "(or any similar government page) on a schedule."
    )

    settings = build_settings_from_sidebar()

    left, right = st.columns([3, 2])
    with left:
        url = section_website()
        run_at = section_schedule()
        section_download_folder()
        section_file_type()
        section_controls(url, run_at, settings)
        section_status()
    with right:
        render_dashboard()
        section_logs()

    st.divider()
    render_result_preview()
    st.divider()
    render_history()

    # Lightweight auto-refresh while a job is scheduled or running so the
    # status line and logs update without freezing the app.
    active = manager.is_running or manager.has_job()
    if st.session_state.get("auto_refresh", True) and active:
        time.sleep(2)
        st.rerun()


if __name__ == "__main__":
    main()
