"""Export TwinMind memories to Markdown files.

Run `python scrape_twinmind_memories.py --login` once to save a browser session,
then run `python scrape_twinmind_memories.py --output memories` to export.
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Sequence, Set, Tuple


LOGIN_URL = "https://app.twinmind.com/login"
APP_ORIGIN = "https://app.twinmind.com"
DEFAULT_AUTH_STATE = Path(".auth") / "twinmind_state.json"
DEFAULT_PROFILE_DIR = Path(".auth") / "twinmind_chrome_profile"
DEFAULT_OUTPUT_DIR = Path("memories")
DEFAULT_DATABASE_PATH = Path("twinmind_memories.db")
DEFAULT_LOG_DATABASE_PATH = Path("twinmind_logs.db")
DEFAULT_BROWSER_CHANNEL = "chrome"

LOGIN_BUTTON_SELECTOR = 'button:text-is("Sign in"), button:text-is("Continue with Google")'
HAMBURGER_SELECTOR = 'button[aria-label="Expand sidebar"], .lucide-menu'
NOTES_SELECTOR = ':text-is("Notes"), :text-is("Memories")'
MEMORIES_BUTTON_SELECTOR = "div.r-1otgn73:nth-child(2)"
MEMORY_LINK_SELECTOR = f'a:is([href^="/m/"], [href^="{APP_ORIGIN}/m/"])'
MEMORY_LIST_SELECTOR = (
    ':is(div.size-full > div:nth-child(1) > ul:nth-child(1), '
    f'ul:has(> li {MEMORY_LINK_SELECTOR}))'
)
# A date header can be collapsed (button only) or contain a list of memories.
DATE_GROUP_SELECTOR = ":has(> button.w-full.text-left)"
INLINE_DATE_SELECTOR = f"{MEMORY_LIST_SELECTOR} > li{DATE_GROUP_SELECTOR}"
MEMORY_ITEM_SELECTOR = (
    f"{MEMORY_LIST_SELECTOR} > li:is(.mb-4, [data-memory-id], :has({MEMORY_LINK_SELECTOR}))"
    f":not({DATE_GROUP_SELECTOR}), "
    f"{MEMORY_LIST_SELECTOR} > li{DATE_GROUP_SELECTOR} > div > ul > li"
)
MEMORY_CLICK_TARGET_SELECTOR = "div:nth-child(1) > div:nth-child(2) > div:nth-child(1)"
MEMORY_CLICK_SELECTORS = (
    MEMORY_LINK_SELECTOR,
    MEMORY_CLICK_TARGET_SELECTOR,
    "button",
    "[role='button']",
    "a:not([href])",
)
MEMORY_DATE_BUTTON_SELECTOR = (
    "xpath=//div[contains(concat(' ', normalize-space(@class), ' '), ' size-full ')]"
    "/div[1]/ul[1]/preceding::ul[li/button][1]/li/button"
)


@dataclass(frozen=True)
class SectionSpec:
    name: str
    tab_selector: str
    copy_selector: str


@dataclass(frozen=True)
class MemoryRecord:
    title: str
    source_index: int
    scraped_at: str
    sections: Dict[str, str]


@dataclass
class ScraperLogger:
    connection: sqlite3.Connection
    debug: bool = False

    def log(
        self,
        level: str,
        event: str,
        message: str,
        memory_link: Optional[str] = None,
        memory_title: Optional[str] = None,
        details: Optional[str] = None,
    ) -> None:
        normalized = level.lower()
        record_log(
            self.connection,
            normalized,
            event,
            message,
            memory_link=memory_link,
            memory_title=memory_title,
            details=details,
        )
        if normalized == "debug" and not self.debug:
            return
        stream = sys.stderr if normalized in {"warning", "error"} else sys.stdout
        print(f"[{normalized}] {message}", file=stream, flush=True)

    def debug_log(self, event: str, message: str, details: Optional[str] = None) -> None:
        self.log("debug", event, message, details=details)

    def info(
        self,
        event: str,
        message: str,
        memory_link: Optional[str] = None,
        memory_title: Optional[str] = None,
        details: Optional[str] = None,
    ) -> None:
        self.log(
            "info",
            event,
            message,
            memory_link=memory_link,
            memory_title=memory_title,
            details=details,
        )

    def warning(
        self,
        event: str,
        message: str,
        memory_link: Optional[str] = None,
        memory_title: Optional[str] = None,
        details: Optional[str] = None,
    ) -> None:
        self.log(
            "warning",
            event,
            message,
            memory_link=memory_link,
            memory_title=memory_title,
            details=details,
        )


SECTIONS: Sequence[SectionSpec] = (
    SectionSpec("Summary", "#tab-summary", "button.select-none:nth-child(3)"),
    SectionSpec("Transcript", "#tab-transcript", ".ml-auto"),
    SectionSpec("Notes", "#tab-notes", r".hover\:bg-accent"),
)


def utc_timestamp() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def sanitize_filename(value: str, fallback: str = "memory") -> str:
    """Return a conservative Markdown filename stem."""
    normalized = re.sub(r"\s+", " ", value).strip()
    normalized = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "-", normalized)
    normalized = re.sub(r"[^A-Za-z0-9._ -]+", "", normalized)
    normalized = re.sub(r"[- ]{2,}", "-", normalized).strip(" .-_")
    if not normalized:
        normalized = fallback
    reserved = {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
    if normalized.upper() in reserved:
        normalized = f"{normalized}-memory"
    return normalized[:120]


def markdown_escape_title(value: str) -> str:
    title = value.strip() or "Untitled Memory"
    return title.replace("\r", " ").replace("\n", " ")


def render_markdown(record: MemoryRecord) -> str:
    lines = [
        f"# {markdown_escape_title(record.title)}",
        "",
        f"- Scraped at: {record.scraped_at}",
        f"- Source index: {record.source_index}",
        "",
    ]
    for section in SECTIONS:
        text = record.sections.get(section.name, "").strip()
        # Windows clipboard text may already contain CRLF before write_text translates LF.
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        lines.extend([f"## {section.name}", "", text or "_No content copied._", ""])
    return "\n".join(lines).rstrip() + "\n"


def unique_markdown_path(
    output_dir: Path, title: str, source_index: int, overwrite: bool = False
) -> Path:
    stem = sanitize_filename(title, fallback=f"memory-{source_index:04d}")
    candidate = output_dir / f"{stem}.md"
    if overwrite or not candidate.exists():
        return candidate
    for suffix in range(2, 10000):
        candidate = output_dir / f"{stem}-{suffix}.md"
        if not candidate.exists():
            return candidate
    raise RuntimeError(f"Could not find an unused filename for {title!r}")


def write_memory_markdown(
    record: MemoryRecord, output_dir: Path, overwrite: bool = False
) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    path = unique_markdown_path(output_dir, record.title, record.source_index, overwrite)
    if path.exists() and not overwrite:
        raise FileExistsError(path)
    path.write_text(render_markdown(record), encoding="utf-8")
    return path


def display_path(path: Path) -> str:
    """Return an absolute path for user-facing logs."""
    return str(_resolved_path(path))


def _resolved_path(path: Path) -> Path:
    """Normalize a local path consistently for display and file access."""
    path_text = str(path)
    if path_text == "~" or path_text.startswith(("~/", "~\\")):
        home = os.environ.get("HOME")
        if home:
            path = Path(home) / path_text[2:] if len(path_text) > 1 else Path(home)
    return path.expanduser().resolve()


@contextmanager
def open_memory_database(database_path: Path) -> Iterator[sqlite3.Connection]:
    """Open the download ledger and create its schema when necessary."""
    database_path = _resolved_path(database_path)
    database_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database_path)) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS memories (
                link TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                successful_download INTEGER NOT NULL DEFAULT 0
                    CHECK (successful_download IN (0, 1))
            )
            """
        )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS crawl_queue (link TEXT PRIMARY KEY, title TEXT NOT NULL)"
        )
        # Also recover attempts made by versions that only had a download ledger.
        unfinished = connection.execute(
            "SELECT link, title FROM memories WHERE successful_download = 0 ORDER BY rowid"
        )
        enqueue_memories(connection, unfinished)
        yield connection


def was_successfully_downloaded(connection: sqlite3.Connection, link: str) -> bool:
    canonical = memory_url(link)
    if not canonical:
        return bool(connection.execute(
            "SELECT 1 FROM memories WHERE link = ? AND successful_download = 1", (link,)
        ).fetchone())
    # Older ledgers can contain full URLs with a query string or fragment.
    return bool(connection.execute(
        """SELECT 1 FROM memories WHERE successful_download = 1
           AND (link = ? OR link = ? OR link GLOB ? OR link GLOB ?) LIMIT 1""",
        (canonical, canonical + "/", canonical + "[?#]*", canonical + "/[?#]*"),
    ).fetchone())


def enqueue_memories(
    connection: sqlite3.Connection, candidates: Iterable[Tuple[str, str]]
) -> None:
    """Save discovered links in FIFO order without counting them as attempts."""
    for url, title in candidates:
        link = memory_url(url)
        if link and not was_successfully_downloaded(connection, link):
            connection.execute(
                "INSERT OR IGNORE INTO crawl_queue (link, title) VALUES (?, ?)", (link, title)
            )
    connection.commit()


def pending_memories(connection: sqlite3.Connection) -> List[Tuple[str, str]]:
    """Snapshot the queue so a failed link cannot immediately retry forever."""
    return connection.execute(
        "SELECT link, title FROM crawl_queue ORDER BY rowid"
    ).fetchall()


def record_download(
    connection: sqlite3.Connection, link: str, title: str, successful: bool
) -> None:
    """Upsert an attempt without ever changing a successful record to failed."""
    connection.execute(
        """
        INSERT INTO memories (link, title, successful_download)
        VALUES (?, ?, ?)
        ON CONFLICT(link) DO UPDATE SET
            title = excluded.title,
            successful_download = MAX(
                memories.successful_download,
                excluded.successful_download
            )
        """,
        (link, title, int(successful)),
    )
    if successful:
        connection.execute("DELETE FROM crawl_queue WHERE link = ?", (memory_url(link) or link,))
        connection.commit()
    else:
        # Click-only rows reveal their link just before extraction.
        enqueue_memories(connection, [(link, title)])


@contextmanager
def open_log_database(database_path: Path) -> Iterator[sqlite3.Connection]:
    """Open the operational log database and create its schema."""
    database_path = _resolved_path(database_path)
    database_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(database_path)
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            level TEXT NOT NULL,
            event TEXT NOT NULL,
            message TEXT NOT NULL,
            memory_link TEXT,
            memory_title TEXT,
            details TEXT
        )
        """
    )
    connection.commit()
    try:
        yield connection
    finally:
        connection.close()


def record_log(
    connection: sqlite3.Connection,
    level: str,
    event: str,
    message: str,
    memory_link: Optional[str] = None,
    memory_title: Optional[str] = None,
    details: Optional[str] = None,
) -> None:
    connection.execute(
        """
        INSERT INTO logs (
            created_at,
            level,
            event,
            message,
            memory_link,
            memory_title,
            details
        )
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (utc_timestamp(), level, event, message, memory_link, memory_title, details),
    )
    connection.commit()


def debug_log(
    enabled: bool, message: str, logger: Optional[ScraperLogger] = None, event: str = "debug"
) -> None:
    if logger:
        logger.debug_log(event, message)
    elif enabled:
        print(f"[debug] {message}", flush=True)


def import_playwright():
    try:
        from playwright.sync_api import Error, TimeoutError, sync_playwright
    except ImportError as exc:
        raise SystemExit(
            "Playwright could not be imported in this Python environment.\n"
            f"Import error: {exc}\n"
            "Recommended setup: `python setup_venv.py`\n"
            "Or, inside an activated virtual environment, run:\n"
            "  python -m pip install --upgrade --force-reinstall -r requirements.txt\n"
            "  python -m playwright install chromium"
        ) from exc
    return Error, TimeoutError, sync_playwright


def windows_chrome_candidates() -> List[Path]:
    candidates = []
    for env_name in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        if env_name == "LOCALAPPDATA":
            env_value = str(Path.home() / "AppData" / "Local")
        else:
            env_value = os.environ.get(env_name)
        if not env_value:
            continue
        base = Path(env_value)
        candidates.append(base / "Google" / "Chrome" / "Application" / "chrome.exe")
    return candidates


def find_chrome_executable(platform: Optional[str] = None) -> Optional[str]:
    current_platform = platform or sys.platform
    if current_platform.startswith("win"):
        for candidate in windows_chrome_candidates():
            if candidate.exists():
                return str(candidate)
        return shutil.which("chrome") or shutil.which("chrome.exe")
    if current_platform == "darwin":
        app_path = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        if app_path.exists():
            return str(app_path)
        return shutil.which("google-chrome") or shutil.which("chrome")
    return (
        shutil.which("google-chrome")
        or shutil.which("google-chrome-stable")
        or shutil.which("chromium-browser")
        or shutil.which("chromium")
    )


def build_manual_login_command(chrome_executable: str, profile_dir: Path) -> List[str]:
    return [chrome_executable, f"--user-data-dir={profile_dir}", LOGIN_URL]


def quote_command(command: Sequence[str]) -> str:
    return " ".join(f'"{part}"' if " " in part else part for part in command)


def save_login_state(
    profile_dir: Path, debug: bool = False, logger: Optional[ScraperLogger] = None
) -> None:
    chrome_executable = find_chrome_executable()
    if not chrome_executable:
        raise SystemExit(
            "Could not find Google Chrome. Install Chrome, then rerun "
            "`python scrape_twinmind_memories.py --login`, or open Chrome manually with "
            f"`--user-data-dir={profile_dir}` and visit {LOGIN_URL}."
        )

    profile_dir.mkdir(parents=True, exist_ok=True)
    command = build_manual_login_command(chrome_executable, profile_dir.resolve())
    debug_log(
        debug,
        f"Launching manual Chrome login: {quote_command(command)}",
        logger,
        event="login_launch",
    )
    messages = [
        "Opening a normal Chrome window with a dedicated TwinMind profile.",
        "Complete the Google/TwinMind login there, then close that Chrome window.",
        "After Chrome is fully closed, return here and press Enter.",
    ]
    for message in messages:
        if logger:
            logger.info("login_instruction", message)
        else:
            print(message, flush=True)
    subprocess.Popen(command)
    input()
    ready_message = f"Manual Chrome profile is ready at {profile_dir}"
    locked_message = (
        "If scraping reports the profile is locked, close every Chrome window using "
        "that profile and rerun the scrape command."
    )
    if logger:
        logger.info("login_profile_ready", ready_message)
        logger.info("login_profile_note", locked_message)
    else:
        print(ready_message, flush=True)
        print(locked_message, flush=True)


def click_first_visible(locator, timeout_ms: int = 5000) -> bool:
    deadline = time.monotonic() + timeout_ms / 1000
    last_error: Optional[Exception] = None
    while time.monotonic() < deadline:
        count = locator.count()
        for index in range(count):
            candidate = locator.nth(index)
            try:
                if candidate.is_visible(timeout=250):
                    candidate.click(timeout=1000)
                    return True
            except Exception as exc:  # Playwright element churn is expected here.
                last_error = exc
        time.sleep(0.15)
    if last_error:
        raise last_error
    return False


def ensure_app_session(page, timeout_cls) -> None:
    page.goto(APP_ORIGIN, wait_until="domcontentloaded")
    page.wait_for_timeout(1500)
    ready = page.locator(
        f"{LOGIN_BUTTON_SELECTOR}, {HAMBURGER_SELECTOR}, {NOTES_SELECTOR}, {MEMORY_LIST_SELECTOR}"
    ).filter(visible=True)
    try:
        ready.first.wait_for(state="visible", timeout=12000)
    except timeout_cls as exc:
        raise RuntimeError(
            "Could not find TwinMind navigation. Check the app or rerun with `--login`."
        ) from exc
    sign_in = page.locator(LOGIN_BUTTON_SELECTOR).filter(visible=True)
    if page.url.startswith(LOGIN_URL) or sign_in.count():
        raise RuntimeError(
            "TwinMind session is not authenticated. Run "
            "`python scrape_twinmind_memories.py --login` first."
        )


def click_if_present(
    page,
    selector: str,
    debug: bool,
    label: str,
    logger: Optional[ScraperLogger] = None,
) -> bool:
    try:
        locator = page.locator(selector)
        if click_first_visible(locator, timeout_ms=3000):
            debug_log(debug, f"Clicked {label}: {selector}", logger, event="click")
            return True
    except Exception as exc:
        debug_log(debug, f"Did not click {label} ({type(exc).__name__}).", logger, event="click_skipped")
    return False


def open_memories(
    page,
    timeout_cls,
    debug: bool = False,
    logger: Optional[ScraperLogger] = None,
) -> None:
    ensure_app_session(page, timeout_cls)
    listing = page.locator(MEMORY_LIST_SELECTOR).first
    # Playwright also considers an off-screen, collapsed sidebar visible.
    if not listing.is_visible() or listing.evaluate("el => el.getBoundingClientRect().right <= 0"):
        click_if_present(page, HAMBURGER_SELECTOR, debug, "sidebar", logger)
        if not listing.is_visible() and not click_if_present(
            page, NOTES_SELECTOR, debug, "Notes or Memories", logger
        ):
            click_if_present(page, MEMORIES_BUTTON_SELECTOR, debug, "Memories", logger)
    try:
        listing.wait_for(state="visible", timeout=15000)
        page.locator(f"{MEMORY_ITEM_SELECTOR}, {INLINE_DATE_SELECTOR}").filter(
            visible=True
        ).first.wait_for(state="visible", timeout=10000)
    except timeout_cls as exc:
        raise RuntimeError(
            "No TwinMind memory rows found. Check that Notes contains memories "
            "and rerun with --debug to check navigation."
        ) from exc


def compact_text(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def candidate_key(text: str, source_index: int) -> str:
    compacted = compact_text(text)
    if compacted:
        return compacted[:500]
    return f"memory-index-{source_index}"


def read_item_title(item, source_index: int) -> str:
    selectors = [MEMORY_CLICK_TARGET_SELECTOR, MEMORY_LINK_SELECTOR, "[role='button']", "div"]
    for selector in selectors:
        try:
            target = item.locator(selector).first
            if not target.is_visible():
                continue
            text = target.inner_text(timeout=1000)
            text = compact_text(text)
            if text:
                return text[:180]
        except Exception:
            continue
    try:
        text = compact_text(item.inner_text(timeout=1000))
        if text:
            return text[:180]
    except Exception:
        pass
    return f"Memory {source_index:04d}"


def read_item_key(item, source_index: int) -> str:
    """Return the most stable available identity for a memory list item.

    TwinMind can render multiple memories with identical visible text.  Prefer
    DOM identifiers and memory links so the scrolling crawler does not mistake
    those distinct rows for the same memory; retain the text key as a
    markup-safe fallback for rows that expose no identifier.
    """
    attribute_candidates = (
        (None, "data-memory-id"),
        (None, "data-id"),
        (MEMORY_LINK_SELECTOR, "href"),
    )
    for selector, attribute in attribute_candidates:
        try:
            target = item.locator(selector).first if selector else item
            if selector and not target.count():
                continue
            value = target.get_attribute(attribute, timeout=1000)
            if attribute == "href" and not (
                value
                and (value.startswith("/m/") or value.startswith(f"{APP_ORIGIN}/m/"))
            ):
                continue
            if value:
                return f"{attribute}:{value}"
        except Exception:
            continue
    try:
        text = item.inner_text(timeout=1000)
        return candidate_key(text, source_index)
    except Exception:
        return f"memory-index-{source_index}"


def memory_url(url: str) -> str:
    """Accept one TwinMind memory ID, dropping transient query and fragment data."""
    path = url.split("#", 1)[0].split("?", 1)[0]
    if path.startswith("/m/"):
        path = APP_ORIGIN + path
    if re.fullmatch(rf"{re.escape(APP_ORIGIN)}/m/[A-Za-z0-9_-]+/?", path):
        return path.rstrip("/")
    return ""


def is_memory_detail_url(url: str) -> bool:
    return url.startswith(APP_ORIGIN + "/m/") and bool(memory_url(url))


def wait_for_memory_detail_url(page, timeout_ms: int = 10000) -> str:
    """Wait briefly for a clicked memory to finish its SPA navigation."""
    try:
        page.wait_for_url(is_memory_detail_url, timeout=timeout_ms)
    except Exception:
        # The caller reports the final URL as a failed click after this bounded wait.
        pass
    return page.url


def click_memory_item(item, page) -> str:
    """Click a memory list item and return the navigated detail URL.

    Tries each selector in ``MEMORY_CLICK_SELECTORS`` in order. When a visible
    target is found, clicks it and waits briefly for SPA navigation. If the
    resulting URL is a memory detail URL it is returned immediately; otherwise
    the next selector is tried. If no nested selector navigates successfully the
    item itself is clicked and the final URL is returned.

    Args:
        item: Playwright ``Locator`` for the memory list row.
        page: Playwright ``Page`` used to detect the post-click URL.

    Returns:
        The page URL after the click. Callers should check
        ``is_memory_detail_url(url)`` to confirm navigation succeeded.
    """
    for selector in MEMORY_CLICK_SELECTORS:
        target = item.locator(selector).first
        try:
            if target.is_visible(timeout=500):
                click_memory_target(target)
                url = wait_for_memory_detail_url(page, timeout_ms=2000)
                if is_memory_detail_url(url):
                    return url
        except Exception:
            continue
    click_memory_target(item)
    return wait_for_memory_detail_url(page)


def click_memory_target(target) -> None:
    """Click a memory even when TwinMind's nested scroller confuses Playwright.

    Opening a memory changes the page layout. Items that remain visible in the
    memories sidebar can then be reported as outside the viewport by
    Playwright's actionability checks, even after it tries to scroll them. A
    native DOM click is an appropriate fallback here because these list items
    are already discovered from TwinMind's visible memories list.
    """
    try:
        target.click(timeout=3000)
    except Exception:
        target.evaluate("element => element.click()")


def click_memory_date(button) -> None:
    click_memory_target(button)


def _restore_memory_list(page, debug: bool = False, logger: Optional[ScraperLogger] = None) -> None:
    """Return from an opened memory detail view to the memories list."""
    if is_memory_detail_url(page.url):
        try:
            page.go_back(wait_until="domcontentloaded", timeout=5000)
            debug_log(
                debug,
                "Returned to the memories list after opening a memory.",
                logger,
                event="navigation_back",
            )
        except Exception as exc:
            debug_log(
                debug,
                f"Could not navigate back after opening a memory: {exc}",
                logger,
                event="navigation_back_failed",
            )
    page.locator(MEMORY_LIST_SELECTOR).first.wait_for(state="visible", timeout=10000)


def read_memory_date_key(button, source_index: int) -> str:
    try:
        text = compact_text(button.inner_text(timeout=1000))
        if text:
            return text[:180]
    except Exception:
        pass
    return f"date-index-{source_index}"


def memory_date_is_selected(button) -> bool:
    """Return whether a date button already represents the displayed list."""
    selected_values = (
        ("aria-selected", "true"),
        ("aria-pressed", "true"),
        ("aria-current", "true"),
        ("data-state", "active"),
    )
    return any(button.get_attribute(name) == value for name, value in selected_values)


def memory_list_content(page) -> str:
    """Read the current list text so a date switch can wait for new content."""
    return page.locator(MEMORY_LIST_SELECTOR).first.inner_text(timeout=1000)


def wait_for_memory_list_change(page, previous_content: str) -> None:
    """Wait until the selected date's list replaces the previously displayed list."""
    page.wait_for_function(
        """([selector, previous]) => {
            const list = document.querySelector(selector);
            return list && list.innerText.trim() && list.innerText !== previous;
        }""",
        arg=[MEMORY_LIST_SELECTOR, previous_content],
        timeout=10000,
    )


def read_clipboard(page) -> str:
    return page.evaluate("navigator.clipboard.readText()")


def clear_clipboard(page) -> None:
    page.evaluate("navigator.clipboard.writeText('')")


def fallback_section_text(
    page, tab_selector: str, copy_selector: str, panel_id: Optional[str] = None
) -> str:
    script = """
    ([tabSelector, copySelector, panelId]) => {
      const tab = document.querySelector(tabSelector);
      const controls = panelId || tab?.getAttribute("aria-controls");
      const controlledPanel = controls ? document.getElementById(controls) : null;
      const visible = el => el && el.getClientRects().length && !el.closest('[hidden]');
      const panels = [...document.querySelectorAll('[role="tabpanel"]')].filter(visible);
      const copy = [...document.querySelectorAll(copySelector)].find(visible);
      const panel = controls ? controlledPanel :
        panels.find(el => el.dataset.state === "active") ||
        (panels.length === 1 ? panels[0] : copy?.closest("section"));
      if (!visible(panel)) return "";
      // Keep line breaks without copying navigation or hidden controls.
      function text(node) {
        if (node.nodeType === Node.TEXT_NODE) return node.textContent;
        if (node.nodeType !== Node.ELEMENT_NODE ||
            node.matches('button, nav, aside, svg, [hidden], [aria-hidden=true]')) return "";
        const style = getComputedStyle(node);
        if (style.display === "none" || style.visibility === "hidden") return "";
        if (node.tagName === "BR") return "\\n";
        const value = Array.from(node.childNodes, text).join("");
        return style.display === "inline" ? value : value + "\\n";
      }
      return text(panel).trim();
    }
    """
    return page.evaluate(script, [tab_selector, copy_selector, panel_id]).strip()


def copy_section_text(
    page,
    section: SectionSpec,
    debug: bool = False,
    logger: Optional[ScraperLogger] = None,
) -> str:
    tab = page.locator(section.tab_selector).or_(
        page.get_by_role("tab", name=section.name, exact=True)
    ).filter(visible=True).first
    debug_log(debug, f"Opening {section.name} tab.", logger, event="section_open")
    tab.click(timeout=8000)
    page.wait_for_timeout(500)
    panel_id = tab.get_attribute("aria-controls")
    scope = page.locator('[role="tabpanel"]').filter(visible=True)
    if panel_id:
        scope = page.locator(f'[id="{panel_id}"]')
        # A valid but empty Notes panel may have zero height.
        scope.first.wait_for(state="attached", timeout=5000)
    if scope.count() == 1:
        # TwinMind shows a non-selectable editing prompt in an empty Notes panel.
        if section.name == "Notes" and scope.locator(
            "p.select-none.pointer-events-none"
        ).first.is_visible():
            debug_log(debug, "Notes panel is empty.", logger, event="notes_empty")
            return ""
        copy = scope.get_by_role("button", name=re.compile(rf"^copy( {section.name})?$", re.I))
        if not copy.count():
            copy = scope.locator(section.copy_selector)
    else:
        # A generic Copy button elsewhere on the page may belong to another note.
        copy = page.get_by_role("button", name=f"Copy {section.name}", exact=True)
        if not copy.count():
            copy = page.locator("main, section").locator(section.copy_selector)
    try:
        if copy.count():
            clear_clipboard(page)
            if click_first_visible(copy, timeout_ms=3000):
                page.wait_for_timeout(600)
                copied = read_clipboard(page).strip()
                if copied:
                    debug_log(
                        debug,
                        f"Copied {section.name} via clipboard ({len(copied)} chars).",
                        logger,
                        event="section_copied",
                    )
                    return copied
        debug_log(
            debug,
            f"No clipboard copy for {section.name}. Using section text.",
            logger,
            event="clipboard_fallback",
        )
    except Exception as exc:
        debug_log(
            debug,
            f"Clipboard copy failed for {section.name} ({type(exc).__name__}).",
            logger,
            event="clipboard_copy_failed",
        )
    fallback = fallback_section_text(page, section.tab_selector, section.copy_selector, panel_id)
    debug_log(
        debug,
        f"Fallback captured {section.name} ({len(fallback)} chars).",
        logger,
        event="section_fallback_captured",
    )
    return fallback


@dataclass
class MemoryCrawler:
    """One authenticated crawl, shared across dates, scrolls and queued retries."""

    database: sqlite3.Connection
    output_dir: Path
    overwrite: bool = False
    limit: Optional[int] = None
    debug: bool = False
    written: List[Path] = field(default_factory=list)
    logger: Optional[ScraperLogger] = None
    visited: Set[str] = field(default_factory=set)
    failures: int = 0
    skipped: int = 0

    @property
    def full(self) -> bool:
        return self.limit is not None and len(self.written) >= self.limit

    def fail(self, event: str, message: str) -> None:
        self.failures += 1
        if self.logger:
            self.logger.warning(event, message)
        else:
            print(message, file=sys.stderr)

    def resume(self, page) -> None:
        """Try pending links once, even if their list rows are no longer visible."""
        if self.full:
            return
        for link, title in pending_memories(self.database):
            if self.full:
                break
            self.visit(page, link, title, navigate=True)

    def should_skip(self, link: str) -> bool:
        """Check known links before clicking and click-only links after opening."""
        if link in self.visited:
            return True
        if not self.overwrite and was_successfully_downloaded(self.database, link):
            self.visited.add(link)
            self.skipped += 1
            debug_log(self.debug, "Already downloaded.", self.logger, "memory_skip_downloaded")
            return True
        return False

    def visit(self, page, url: str, title: str, navigate: bool = False) -> None:
        """Export the opened memory, or navigate to a pending link first."""
        link = memory_url(url)
        if self.full or not link or self.should_skip(link):
            return
        self.visited.add(link)
        index = len(self.visited)

        # Commit before navigation/extraction. A crash leaves this link queued.
        record_download(self.database, link, title, successful=False)
        try:
            if navigate:
                debug_log(self.debug, "Opening queued memory.", self.logger, "queue_resume")
                page.goto(link, wait_until="domcontentloaded", timeout=30000)
                if memory_url(page.url) != link:
                    raise RuntimeError("Unexpected detail page.")
            sections = {
                section.name: copy_section_text(page, section, self.debug, self.logger)
                for section in SECTIONS
            }
            if memory_url(page.url) != link:
                raise RuntimeError("Detail page changed during extraction.")
            if not any(text.strip() for text in sections.values()):
                self.fail("memory_skipped", f"Memory {index} has no section content.")
                return
            record = MemoryRecord(title, index, utc_timestamp(), sections)
            path = write_memory_markdown(record, self.output_dir, overwrite=self.overwrite)
        except Exception as exc:
            # A single inaccessible page must not prevent later queued work.
            self.fail("memory_skipped", f"Skipped memory {index} ({type(exc).__name__}).")
            return
        record_download(self.database, link, title, successful=True)
        self.written.append(path)
        if self.logger:
            self.logger.info("memory_written", f"Wrote {path}", memory_link=link, memory_title=title)
        else:
            print(f"Wrote {path}", flush=True)


def scrape_visible_items(
    page,
    database: sqlite3.Connection,
    seen: Set[str],
    output_dir: Path,
    overwrite: bool,
    limit: Optional[int],
    debug: bool,
    written: List[Path],
    logger: Optional[ScraperLogger] = None,
    *,
    crawler: Optional[MemoryCrawler] = None,
    rows=None,
) -> None:
    crawler = crawler or MemoryCrawler(database, output_dir, overwrite, limit, debug, written, logger)
    if crawler.full:
        return
    items = page.locator(MEMORY_ITEM_SELECTOR) if rows is None else rows
    count = items.count()
    debug_log(debug, f"Found {count} memory candidates.", logger, "visible_candidates")
    candidates = []
    occurrences: Dict[str, int] = {}
    for index in range(count):
        item = items.nth(index)
        key = read_item_key(item, index + 1)
        link = ""
        if key.startswith("href:"):
            link = memory_url(key[5:])
            if not link:
                continue
        elif key.startswith(("data-id:", "data-memory-id:")):
            anchor = item.locator(MEMORY_LINK_SELECTOR).first
            if anchor.count():
                link = memory_url(anchor.get_attribute("href") or "")
                if not link:
                    continue
        else:
            # Two click-only rows can have identical visible text in one date.
            occurrences[key] = occurrences.get(key, 0) + 1
            key = f"text:{occurrences[key]}:{key}"
        if key in seen:
            continue
        seen.add(key)
        title = read_item_title(item, index + 1)
        candidates.append((item, link, title))

    # Persist all known URLs before the first click can replace the list.
    enqueue_memories(database, ((url, title) for _, url, title in candidates if url))
    for item, expected, title in candidates:
        if crawler.full:
            return
        if expected and crawler.should_skip(expected):
            continue
        link = ""
        try:
            try:
                link = click_memory_item(item, page)
            except Exception as exc:
                crawler.fail("memory_skipped", f"Could not open memory ({type(exc).__name__}).")
                continue
            if not is_memory_detail_url(link) or (expected and memory_url(link) != expected):
                crawler.fail("memory_detail_not_opened", "Click did not open the expected memory.")
                continue
            crawler.visit(page, link, title)
        finally:
            if link or is_memory_detail_url(page.url):
                _restore_memory_list(page, debug, logger)


def _move_memory_list(page, reset: bool) -> dict:
    """Scroll the list or its nearest scrolling container."""
    script = """
    ([selector, reset]) => {
      let list = document.querySelector(selector);
      if (!list) return { moved: false, reason: "missing-list" };
      for (let node = list; node && node !== document.body; node = node.parentElement) {
        if (node.scrollHeight > node.clientHeight &&
            /auto|scroll/.test(getComputedStyle(node).overflowY)) {
          list = node;
          break;
        }
      }
      const before = list.scrollTop;
      const maxTop = Math.max(0, list.scrollHeight - list.clientHeight);
      list.scrollTop = reset ? 0 : Math.min(maxTop, before + list.clientHeight * 0.85);
      return {
        moved: list.scrollTop !== before,
        before,
        after: list.scrollTop,
        maxTop,
        scrollHeight: list.scrollHeight,
        clientHeight: list.clientHeight
      };
    }
    """
    return page.evaluate(script, [MEMORY_LIST_SELECTOR, reset])


def scroll_memory_list(
    page, debug: bool = False, logger: Optional[ScraperLogger] = None
) -> bool:
    result = _move_memory_list(page, reset=False)
    debug_log(debug, f"Scroll result: {result}", logger, event="scroll")
    if result.get("moved"):
        page.wait_for_timeout(900)
        return True
    page.mouse.wheel(0, 900)
    page.wait_for_timeout(900)
    return False


def reset_memory_list_scroll(
    page, debug: bool = False, logger: Optional[ScraperLogger] = None
) -> None:
    try:
        did_reset = _move_memory_list(page, reset=True)
        debug_log(
            debug,
            f"Reset memory list scroll: {did_reset}",
            logger,
            event="scroll_reset",
        )
    except Exception as exc:
        debug_log(
            debug,
            f"Could not reset memory list scroll: {exc}",
            logger,
            event="scroll_reset_failed",
        )


def scrape_current_memory_list(
    page,
    database: sqlite3.Connection,
    seen: Set[str],
    output_dir: Path,
    overwrite: bool,
    limit: Optional[int],
    debug: bool,
    written: List[Path],
    logger: Optional[ScraperLogger] = None,
    *,
    crawler: Optional[MemoryCrawler] = None,
) -> None:
    crawler = crawler or MemoryCrawler(database, output_dir, overwrite, limit, debug, written, logger)
    stagnant_rounds = 0
    while not crawler.full:
        before_seen = len(seen)
        scrape_visible_items(
            page, database, seen, output_dir, overwrite, limit, debug, written,
            logger, crawler=crawler,
        )
        if crawler.full:
            break
        moved = scroll_memory_list(page, debug, logger)
        stagnant_rounds = stagnant_rounds + 1 if len(seen) == before_seen and not moved else 0
        if stagnant_rounds >= 2:
            break


def crawl_inline_dates(page, crawler: MemoryCrawler) -> None:
    """Expand one date at a time, including groups appended as the list scrolls."""
    groups = page.locator(INLINE_DATE_SELECTOR)
    seen_rows: Dict[Tuple[str, int], Set[str]] = {}
    sizes: Dict[Tuple[str, int], int] = {}
    idle = 0
    while not crawler.full:
        # Snapshot only the current headers. Locators resolve again after each back.
        headers = groups.evaluate_all(
            """groups => groups.map(g => [
              g.querySelector(':scope > button').innerText.trim(),
              g.querySelectorAll(':scope > div > ul > li').length
            ])"""
        )
        occurrences: Dict[str, int] = {}
        progressed = False
        for index, (label, count) in enumerate(headers):
            if crawler.full:
                return
            occurrences[label] = occurrences.get(label, 0) + 1
            key = (label, occurrences[label])
            if key in sizes and count <= sizes[key]:
                continue
            sizes[key] = count
            seen = seen_rows.setdefault(key, set())
            before = len(seen)
            group = groups.nth(index)
            rows = group.locator(":scope > div > ul > li").filter(visible=True)
            try:
                if not rows.count():
                    click_memory_date(group.locator(":scope > button").first)
                    rows.first.wait_for(state="visible", timeout=10000)
                    debug_log(crawler.debug, "Expanded date group.", crawler.logger, "date_expanded")
                sizes[key] = rows.count()
            except Exception as exc:
                crawler.fail("date_skipped", f"Could not expand a date ({type(exc).__name__}).")
                continue
            scrape_visible_items(
                page, crawler.database, seen, crawler.output_dir, crawler.overwrite,
                crawler.limit, crawler.debug, crawler.written, crawler.logger,
                crawler=crawler, rows=rows,
            )
            progressed |= len(seen) > before
        if crawler.full:
            return
        moved = scroll_memory_list(page, crawler.debug, crawler.logger)
        idle = idle + 1 if not progressed and not moved else 0
        if idle >= 2:
            return


def scrape_date_groups(
    page,
    database: sqlite3.Connection,
    seen: Set[str],
    output_dir: Path,
    overwrite: bool,
    limit: Optional[int],
    debug: bool,
    written: List[Path],
    logger: Optional[ScraperLogger] = None,
    *,
    crawler: Optional[MemoryCrawler] = None,
) -> None:
    crawler = crawler or MemoryCrawler(database, output_dir, overwrite, limit, debug, written, logger)
    if page.locator(INLINE_DATE_SELECTOR).count():
        crawl_inline_dates(page, crawler)
        return
    date_locator = page.locator(MEMORY_DATE_BUTTON_SELECTOR)
    try:
        date_locator.first.wait_for(state="visible", timeout=3000)
    except Exception as exc:
        debug_log(
            debug,
            f"Memory date list not found; scraping current list only: {exc}",
            logger,
            event="date_list_missing",
        )
        scrape_current_memory_list(
            page, database, seen, output_dir, overwrite, limit, debug, written,
            logger=logger, crawler=crawler,
        )
        return

    visited_dates: Set[str] = set()
    date_index = 0
    while limit is None or len(written) < limit:
        date_locator = page.locator(MEMORY_DATE_BUTTON_SELECTOR)
        count = date_locator.count()
        if date_index >= count:
            break
        button = date_locator.nth(date_index)
        date_key = read_memory_date_key(button, date_index + 1)
        date_index += 1
        if date_key in visited_dates:
            debug_log(
                debug,
                f"Skipping already visited memory date {date_key!r}.",
                logger,
                event="date_skip_duplicate",
            )
            continue
        visited_dates.add(date_key)
        try:
            was_selected = memory_date_is_selected(button)
            previous_content = memory_list_content(page)
            click_memory_date(button)
            debug_log(
                debug,
                f"Clicked memory date {date_key!r}.",
                logger,
                event="date_clicked",
            )
            if not was_selected:
                try:
                    wait_for_memory_list_change(page, previous_content)
                except Exception as exc:
                    debug_log(
                        debug,
                        f"Memory date {date_key!r} did not change after click; "
                        f"scraping visible list: {exc}",
                        logger,
                        event="date_list_unchanged",
                    )
            page.locator(MEMORY_LIST_SELECTOR).first.wait_for(
                state="visible", timeout=10000
            )
            reset_memory_list_scroll(page, debug, logger)
        except Exception as exc:
            crawler.fail("date_skipped", f"Could not open a date ({type(exc).__name__}).")
            continue
        date_seen: Set[str] = set()
        scrape_current_memory_list(
            page, database, date_seen, output_dir, overwrite, limit, debug, written,
            logger=logger, crawler=crawler,
        )


def scrape_memories(
    profile_dir: Path,
    output_dir: Path,
    limit: Optional[int],
    headless: bool,
    overwrite: bool,
    debug: bool,
    browser_channel: str,
    database_path: Path = DEFAULT_DATABASE_PATH,
    log_database_path: Path = DEFAULT_LOG_DATABASE_PATH,
) -> List[Path]:
    written: List[Path] = []
    seen: Set[str] = set()
    with open_log_database(log_database_path) as log_database:
        logger = ScraperLogger(log_database, debug=debug)
        logger.info("export_start", f"Starting TwinMind export to {output_dir}")
        logger.info(
            "database_path",
            f"Using download ledger at {display_path(database_path)}",
        )
        logger.info(
            "log_database_path",
            f"Using operational log database at {display_path(log_database_path)}",
        )
        if not profile_dir.exists():
            message = (
                f"Missing Chrome profile at {profile_dir}. Run "
                "`python scrape_twinmind_memories.py --login` first."
            )
            logger.warning("missing_profile", message)
            raise SystemExit(1)
        BrowserError, TimeoutError, sync_playwright = import_playwright()
        with open_memory_database(database_path) as database, sync_playwright() as playwright:
            try:
                context = playwright.chromium.launch_persistent_context(
                    user_data_dir=str(profile_dir.resolve()),
                    channel=browser_channel,
                    headless=headless,
                )
            except BrowserError as exc:
                raise RuntimeError(
                    "Could not start the browser. Check --browser-channel and close "
                    "any Chrome window using the dedicated TwinMind profile."
                ) from exc
            with closing(context):
                try:
                    context.grant_permissions(
                        ["clipboard-read", "clipboard-write"], origin=APP_ORIGIN
                    )
                except BrowserError:
                    logger.warning("clipboard_permissions", "Could not grant clipboard permissions.")
                page = context.pages[0] if context.pages else context.new_page()
                crawler = MemoryCrawler(database, output_dir, overwrite, limit, debug, written, logger)
                try:
                    if pending_memories(database):
                        ensure_app_session(page, TimeoutError)
                        crawler.resume(page)
                    if not crawler.full:
                        open_memories(page, TimeoutError, debug, logger)
                        scrape_date_groups(
                            page, database, seen, output_dir, overwrite, limit, debug, written,
                            logger, crawler=crawler,
                        )
                        # Rows may have disappeared between discovery and clicking.
                        crawler.resume(page)
                except BrowserError as exc:
                    raise RuntimeError(
                        "TwinMind navigation failed. Check your connection and rerun with --debug."
                    ) from exc
            logger.info(
                "crawl_summary",
                f"Crawl visited {len(crawler.visited)} unique links, wrote {len(written)}, "
                f"skipped {crawler.skipped} previously downloaded, encountered "
                f"{crawler.failures} failures and left {len(pending_memories(database))} queued.",
            )
        if crawler.failures and not written:
            raise RuntimeError(
                f"No memories exported. {crawler.failures} attempts failed. "
                "Rerun with --debug to check navigation and section extraction."
            )
        logger.info(
            "export_complete", f"Exported {len(written)} TwinMind memories to {output_dir}"
        )
    return written


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Export TwinMind memories to Markdown.")
    parser.add_argument("--login", action="store_true", help="Open a browser and save login state.")
    parser.add_argument(
        "--auth-state",
        type=Path,
        default=DEFAULT_AUTH_STATE,
        help="Deprecated. Use --profile-dir instead.",
    )
    parser.add_argument(
        "--profile-dir",
        type=Path,
        default=DEFAULT_PROFILE_DIR,
        help=f"Dedicated Chrome profile directory. Default: {DEFAULT_PROFILE_DIR}",
    )
    parser.add_argument(
        "--browser-channel",
        default=DEFAULT_BROWSER_CHANNEL,
        help=f"Playwright browser channel for scraping. Default: {DEFAULT_BROWSER_CHANNEL}",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help=f"Directory for Markdown exports. Default: {DEFAULT_OUTPUT_DIR}",
    )
    parser.add_argument(
        "--database",
        type=Path,
        default=DEFAULT_DATABASE_PATH,
        help=f"SQLite download ledger. Default: {DEFAULT_DATABASE_PATH}",
    )
    parser.add_argument(
        "--log-database",
        type=Path,
        default=DEFAULT_LOG_DATABASE_PATH,
        help=f"SQLite operational log database. Default: {DEFAULT_LOG_DATABASE_PATH}",
    )
    parser.add_argument("--limit", type=int, help="Export at most N memories.")
    parser.add_argument("--headless", action="store_true", help="Run export browser headlessly.")
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite an existing Markdown file with the same sanitized title.",
    )
    parser.add_argument("--debug", action="store_true", help="Print selector and fallback details.")
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    if args.limit is not None and args.limit < 1:
        raise SystemExit("--limit must be a positive integer.")
    if args.login:
        with open_log_database(args.log_database) as log_database:
            logger = ScraperLogger(log_database, debug=args.debug)
            save_login_state(args.profile_dir, debug=args.debug, logger=logger)
        return 0
    try:
        scrape_memories(
            profile_dir=args.profile_dir,
            output_dir=args.output,
            limit=args.limit,
            headless=args.headless,
            overwrite=args.overwrite,
            debug=args.debug,
            browser_channel=args.browser_channel,
            database_path=args.database,
            log_database_path=args.log_database,
        )
    except RuntimeError as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
