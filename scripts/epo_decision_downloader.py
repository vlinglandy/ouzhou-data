#!/usr/bin/env python3
import argparse
import csv
import hashlib
import html as html_lib
import json
import random
import re
import shutil
import sqlite3
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from datetime import timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Dict, List, Optional, Sequence
from urllib.parse import parse_qs, urljoin, urlparse


REGISTER_URL = "https://register.epo.org/application?number={number}&lng=en&tab=doclist"
REQUIRED_COLUMNS = {
    "ep_appln_nr",
    "ep_register_id",
    "ep_appln_id",
    "inpadoc_family_id",
    "ep_decision",
    "ep_decision_date",
    "ep_filing_date",
}
FINAL_STATUSES = {"downloaded", "not_found", "ambiguous", "skipped"}
BLOCKED_MARKERS = {
    "cloudflare_challenge": (
        "cf-mitigated",
        "challenges.cloudflare.com",
        "__cf_bm",
        "checking if the site connection is secure",
    ),
    "register_rejection": (
        "requestvolumequota",
        "datasizequota",
        "robotabuse",
        "distributedipusage",
        "restrictedrequest",
        "restrictedcontent",
        "blacklist",
    ),
    "session_or_login": (
        "your session has expired",
        "please log in",
        "sign in",
    ),
}


class CsvInputError(ValueError):
    pass


class RegisterBlockedError(RuntimeError):
    pass


class FileSafetyError(RuntimeError):
    pass


@dataclass(frozen=True)
class DownloadTask:
    ep_appln_nr: str
    ep_register_id: str
    ep_decision: str
    ep_decision_date: str
    row: Dict[str, str]

    @property
    def url(self) -> str:
        return build_register_url(self.ep_register_id)


@dataclass(frozen=True)
class DocumentCandidate:
    title: str
    date: str = ""
    document_id: str = ""
    href: str = ""
    row_text: str = ""


@dataclass(frozen=True)
class DocumentSelection:
    status: str
    decision_type: Optional[str] = None
    document: Optional[DocumentCandidate] = None
    reason: str = ""


@dataclass(frozen=True)
class AntiRiskConfig:
    max_requests_per_minute: int = 6
    max_concurrency: int = 1
    min_delay_seconds: float = 4.0
    max_delay_seconds: float = 12.0
    pause_every_min: int = 80
    pause_every_max: int = 120
    pause_min_seconds: int = 600
    pause_max_seconds: int = 1200
    max_retries: int = 3


def build_register_url(ep_register_id: str) -> str:
    value = ep_register_id.strip().upper()
    if not value.startswith("EP"):
        value = f"EP{value}"
    return REGISTER_URL.format(number=value)


def load_tasks(csv_path: Path) -> List[DownloadTask]:
    tasks: List[DownloadTask] = []
    seen = set()
    with csv_path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            raise CsvInputError(f"CSV has no header: {csv_path}")
        missing = REQUIRED_COLUMNS.difference(reader.fieldnames)
        if missing:
            raise CsvInputError(f"CSV missing columns: {', '.join(sorted(missing))}")
        for line_no, row in enumerate(reader, start=2):
            ep_appln_nr = (row.get("ep_appln_nr") or "").strip()
            ep_register_id = (row.get("ep_register_id") or "").strip().upper()
            if not ep_register_id and ep_appln_nr:
                ep_register_id = f"EP{ep_appln_nr}"
            if not ep_register_id:
                raise CsvInputError(f"Line {line_no} has no ep_register_id or ep_appln_nr")
            if not ep_register_id.startswith("EP"):
                ep_register_id = f"EP{ep_register_id}"
            if ep_register_id in seen:
                continue
            seen.add(ep_register_id)
            tasks.append(
                DownloadTask(
                    ep_appln_nr=ep_appln_nr,
                    ep_register_id=ep_register_id,
                    ep_decision=(row.get("ep_decision") or "").strip(),
                    ep_decision_date=(row.get("ep_decision_date") or "").strip(),
                    row=dict(row),
                )
            )
    return tasks


def detect_blocked_page(html_or_text: str) -> Optional[str]:
    text = html_or_text.lower()
    for reason, markers in BLOCKED_MARKERS.items():
        if any(marker in text for marker in markers):
            return reason
    return None


class GuardedRequestPlanner:
    def __init__(self, config: AntiRiskConfig):
        if config.max_requests_per_minute > 6:
            raise RegisterBlockedError(
                "Refusing to run above 6 requests/minute; EPO public limit is 10/minute."
            )
        if config.max_concurrency != 1:
            raise RegisterBlockedError("Refusing concurrent Register GUI access.")
        if config.min_delay_seconds < 1:
            raise RegisterBlockedError("Refusing sub-second pacing.")
        self.config = config
        self._next_allowed_at = 0.0
        self._processed_since_pause = 0
        self._pause_after = random.randint(config.pause_every_min, config.pause_every_max)

    def wait_before_request(self) -> None:
        now = time.monotonic()
        if now < self._next_allowed_at:
            time.sleep(self._next_allowed_at - now)
        delay = random.uniform(self.config.min_delay_seconds, self.config.max_delay_seconds)
        per_minute_delay = 60.0 / float(self.config.max_requests_per_minute)
        self._next_allowed_at = time.monotonic() + max(delay, per_minute_delay)

    def maybe_long_pause(self) -> None:
        self._processed_since_pause += 1
        if self._processed_since_pause < self._pause_after:
            return
        time.sleep(random.randint(self.config.pause_min_seconds, self.config.pause_max_seconds))
        self._processed_since_pause = 0
        self._pause_after = random.randint(
            self.config.pause_every_min,
            self.config.pause_every_max,
        )

    def assert_safe_response(self, html_or_text: str) -> None:
        reason = detect_blocked_page(html_or_text)
        if reason:
            raise RegisterBlockedError(
                f"EPO/Register protection or login state detected: {reason}. "
                "Stop automated requests and recover the browser session manually."
            )


def _normalise_title(title: str) -> str:
    return re.sub(r"\s+", " ", title.strip().lower())


def _decision_type(title: str) -> Optional[str]:
    text = _normalise_title(title)
    if re.search(r"\b(grant|granted|granting)\b", text):
        return "grant"
    if re.search(r"\b(refuse|refused|refusing|refusal|reject|rejected|rejecting|rejection)\b", text):
        return "refuse"
    return None


def _strong_score(title: str, decision_type: str) -> int:
    text = _normalise_title(title)
    if decision_type == "grant" and "decision to grant a european patent" in text:
        return 100
    if decision_type == "refuse" and "decision to refuse the application" in text:
        return 100
    if text.startswith("decision to grant") or text.startswith("decision to refuse"):
        return 70
    if "decision" in text:
        return 40
    return 10


def _parse_date(value: str) -> Optional[datetime]:
    text = value.strip()
    if not text:
        return None
    text = text.replace("-", ".").replace("/", ".")
    formats = [
        "%d.%m.%Y",
        "%Y.%m.%d",
        "%d%b%Y",
        "%d %b %Y",
        "%d %B %Y",
        "%Y-%m-%d",
    ]
    for fmt in formats:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    m = re.fullmatch(r"(\d{1,2})([a-zA-Z]{3})(\d{4})", text)
    if m:
        try:
            return datetime.strptime(" ".join(m.groups()), "%d %b %Y")
        except ValueError:
            return None
    return None


def select_decision_document(
    candidates: Sequence[DocumentCandidate],
    expected_date: str = "",
) -> DocumentSelection:
    scored = []
    for doc in candidates:
        decision_type = _decision_type(doc.title)
        if not decision_type:
            continue
        scored.append((_strong_score(doc.title, decision_type), decision_type, doc))

    if not scored:
        return DocumentSelection(status="not_found", reason="No refuse/grant decision title found")

    scored.sort(key=lambda item: item[0], reverse=True)
    top_score = scored[0][0]
    top = [item for item in scored if item[0] == top_score]
    if len(top) == 1:
        _, decision_type, doc = top[0]
        return DocumentSelection(status="selected", decision_type=decision_type, document=doc)

    expected = _parse_date(expected_date)
    if expected:
        dated = []
        for score, decision_type, doc in top:
            parsed = _parse_date(doc.date)
            if parsed:
                dated.append((abs((parsed - expected).days), score, decision_type, doc))
        if dated:
            dated.sort(key=lambda item: item[0])
            if len(dated) == 1 or dated[0][0] < dated[1][0]:
                _, _, decision_type, doc = dated[0]
                return DocumentSelection(status="selected", decision_type=decision_type, document=doc)

    return DocumentSelection(
        status="ambiguous",
        reason="Multiple refuse/grant candidates with no unique best match",
    )


def sanitize_part(value: str, max_len: int = 80) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", value.strip())
    cleaned = re.sub(r"_+", "_", cleaned).strip("._")
    return (cleaned or "document")[:max_len]


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def safe_pdf_filename(
    out_dir: Path,
    ep_register_id: str,
    decision_type: str,
    document_date: str,
    title: str,
    document_id: str,
    source_path: Path,
) -> Path:
    with source_path.open("rb") as handle:
        header = handle.read(5)
    if header != b"%PDF-":
        raise FileSafetyError(f"Downloaded file is not a PDF: {source_path}")

    digest = sha256_file(source_path)[:12]
    parts = [
        sanitize_part(ep_register_id, 20),
        sanitize_part(decision_type, 12),
        sanitize_part(document_date or "undated", 20),
        sanitize_part(title, 70),
        sanitize_part(document_id or digest, 24),
    ]
    out_dir.mkdir(parents=True, exist_ok=True)
    return out_dir / ("_".join(parts) + ".pdf")


class StateStore:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path)

    def _init(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                create table if not exists downloads (
                    ep_register_id text primary key,
                    ep_appln_nr text,
                    decision_expected text,
                    status text not null,
                    attempts integer not null default 0,
                    matched_title text,
                    matched_date text,
                    decision_type text,
                    file_path text,
                    sha256 text,
                    last_error text,
                    updated_at text not null
                )
                """
            )

    def should_skip(self, ep_register_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "select status from downloads where ep_register_id = ?",
                (ep_register_id,),
            ).fetchone()
        return bool(row and row[0] in FINAL_STATUSES)

    def count_downloaded(self) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "select count(*) from downloads where status = 'downloaded'"
            ).fetchone()
        return int(row[0]) if row else 0

    def count_final(self) -> int:
        with self._connect() as conn:
            row = conn.execute(
                f"select count(*) from downloads where status in ({', '.join('?' for _ in FINAL_STATUSES)})",
                tuple(FINAL_STATUSES),
            ).fetchone()
        return int(row[0]) if row else 0
    def mark_status(
        self,
        ep_register_id: str,
        ep_appln_nr: str,
        decision_expected: str,
        status: str,
        last_error: str = "",
        matched_title: str = "",
        matched_date: str = "",
        decision_type: str = "",
        file_path: str = "",
        sha256: str = "",
    ) -> None:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        with self._connect() as conn:
            conn.execute(
                """
                insert into downloads (
                    ep_register_id, ep_appln_nr, decision_expected, status, attempts,
                    matched_title, matched_date, decision_type, file_path, sha256,
                    last_error, updated_at
                ) values (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)
                on conflict(ep_register_id) do update set
                    status = excluded.status,
                    attempts = downloads.attempts + 1,
                    matched_title = excluded.matched_title,
                    matched_date = excluded.matched_date,
                    decision_type = excluded.decision_type,
                    file_path = excluded.file_path,
                    sha256 = excluded.sha256,
                    last_error = excluded.last_error,
                    updated_at = excluded.updated_at
                """,
                (
                    ep_register_id,
                    ep_appln_nr,
                    decision_expected,
                    status,
                    matched_title,
                    matched_date,
                    decision_type,
                    file_path,
                    sha256,
                    last_error,
                    now,
                ),
            )

    def mark_downloaded(
        self,
        ep_register_id: str,
        ep_appln_nr: str,
        decision_expected: str,
        title: str,
        decision_type: str,
        file_path: str,
        sha256: str,
        matched_date: str = "",
    ) -> None:
        self.mark_status(
            ep_register_id=ep_register_id,
            ep_appln_nr=ep_appln_nr,
            decision_expected=decision_expected,
            status="downloaded",
            matched_title=title,
            matched_date=matched_date,
            decision_type=decision_type,
            file_path=file_path,
            sha256=sha256,
        )


def append_manifest(manifest_path: Path, payload: Dict[str, str]) -> None:
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    with manifest_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")


class _DoclistHTMLParser(HTMLParser):
    def __init__(self, base_url: str):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.rows: List[List[Dict[str, str]]] = []
        self._current_row: Optional[List[Dict[str, str]]] = None
        self._current_cell: Optional[Dict[str, str]] = None
        self._active_link_href = ""

    def handle_starttag(self, tag: str, attrs) -> None:
        attrs_dict = dict(attrs)
        if tag == "tr":
            self._current_row = []
        elif tag in {"td", "th"} and self._current_row is not None:
            self._current_cell = {"text": "", "href": ""}
        elif tag == "a" and self._current_cell is not None:
            self._active_link_href = urljoin(self.base_url, attrs_dict.get("href", ""))
            if not self._current_cell.get("href"):
                self._current_cell["href"] = self._active_link_href

    def handle_data(self, data: str) -> None:
        if self._current_cell is not None:
            self._current_cell["text"] += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "a":
            self._active_link_href = ""
        elif tag in {"td", "th"} and self._current_cell is not None:
            self._current_cell["text"] = re.sub(r"\s+", " ", self._current_cell["text"]).strip()
            if self._current_row is not None:
                self._current_row.append(self._current_cell)
            self._current_cell = None
        elif tag == "tr" and self._current_row is not None:
            if any(cell.get("text") or cell.get("href") for cell in self._current_row):
                self.rows.append(self._current_row)
            self._current_row = None


def _extract_date(text: str) -> str:
    match = re.search(
        r"\b\d{1,2}[./-]\d{1,2}[./-]\d{4}\b|\b\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}\b",
        text,
    )
    return match.group(0) if match else ""


def _document_id_from_href(href: str, fallback: str) -> str:
    if not href:
        return fallback
    query = parse_qs(urlparse(href).query)
    values = query.get("documentId") or query.get("documentid")
    return values[0] if values else fallback


def _normalise_document_href(href: str, base_url: str) -> str:
    value = href.strip()
    match = re.match(r"javascript:\s*NewSideWindow\('([^']+)'", value, re.I)
    if match:
        value = html_lib.unescape(match.group(1))
    return urljoin(base_url, value)


def parse_doclist_html(html: str, base_url: str) -> List[DocumentCandidate]:
    parser = _DoclistHTMLParser(base_url)
    parser.feed(html)
    candidates: List[DocumentCandidate] = []
    for index, row in enumerate(parser.rows):
        row_text = " ".join(cell["text"] for cell in row if cell.get("text")).strip()
        link_cells = [cell for cell in row if cell.get("href")]
        title = ""
        href = ""
        if link_cells:
            title = link_cells[-1].get("text", "").strip()
            href = _normalise_document_href(link_cells[-1].get("href", ""), base_url)
        elif row_text:
            title = row_text
        if not title and not row_text:
            continue
        candidates.append(
            DocumentCandidate(
                title=title,
                date=_extract_date(row_text),
                document_id=_document_id_from_href(href, str(index)),
                href=href,
                row_text=row_text,
            )
        )
    return candidates


def extract_candidates_from_browser(page) -> List[DocumentCandidate]:
    return parse_doclist_html(page.content(), page.url)


def _write_pdf_response(response, out_dir: Path, prefix: str) -> Optional[Path]:
    if response is None or not response.ok:
        return None
    content_type = (response.headers.get("content-type") or "").lower()
    body = response.body()
    if not (body.startswith(b"%PDF-") or "application/pdf" in content_type):
        text = body[:12000].decode("utf-8", errors="ignore")
        if detect_blocked_page(text):
            raise RegisterBlockedError(
                "Protection page returned while requesting the selected document."
            )
        return None
    out_dir.mkdir(parents=True, exist_ok=True)
    temp_path = out_dir / f".tmp_{int(time.time())}_{sanitize_part(prefix, 40)}.pdf"
    temp_path.write_bytes(body)
    return temp_path


def download_selected_document(page, document: DocumentCandidate, out_dir: Path) -> Path:
    link = page.locator(f"a[href='{document.href}']").first if document.href else None
    if link is None:
        link = page.get_by_text(document.title, exact=False).first

    try:
        with page.expect_download(timeout=15000) as download_info:
            link.click()
        download = download_info.value
        suggested = sanitize_part(download.suggested_filename or "download.pdf")
        temp_path = out_dir / f".tmp_{int(time.time())}_{suggested}"
        download.save_as(str(temp_path))
        return temp_path
    except Exception:
        if not document.href:
            raise

    response = page.goto(document.href, wait_until="domcontentloaded", timeout=45000)
    temp_path = _write_pdf_response(response, out_dir, document.document_id or document.title)
    if temp_path:
        return temp_path

    content = page.content()
    reason = detect_blocked_page(content)
    if reason:
        raise RegisterBlockedError(f"Protection page detected after document click: {reason}")
    raise FileSafetyError("Selected document did not produce a downloadable PDF response.")


def recover_manual_challenge_if_needed(page, content: str) -> str:
    reason = detect_blocked_page(content)
    if not reason:
        return content
    print(
        f"Manual recovery required ({reason}). Complete the challenge/login in the "
        "browser on the current page, then press Enter to continue.",
        flush=True,
    )
    input()
    try:
        page.wait_for_load_state("domcontentloaded", timeout=15000)
    except Exception:
        pass
    return page.content()


def _log_progress(
    message: str,
    *,
    downloaded: int,
    total: int,
    current_index: int,
    current_label: str,
    current_total: int,
) -> None:
    """Emit a single-line, flushed progress log entry.

    Format: ``[done N/M] message | <current_label> (i/k)``.
    ``current_index`` and ``current_total`` describe the iteration through the
    current run (e.g. task 17 of 100 we are about to process in this session).
    ``downloaded`` and ``total`` describe how many records have already been
    downloaded vs. how many we ultimately want to download this run.
    """
    line = (
        f"[done {downloaded}/{total}] {message} | "
        f"fetching {current_label} ({current_index}/{current_total})"
    )
    print(line, flush=True)

def run_browser_download(args: argparse.Namespace) -> int:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError(
            "Playwright is required for browser mode. Install with: "
            "python3 -m pip install playwright && python3 -m playwright install chromium"
        ) from exc

    tasks = load_tasks(Path(args.input))
    state = StateStore(Path(args.state))
    out_dir = Path(args.out)
    manifest_path = Path(args.manifest)
    planner = GuardedRequestPlanner(
        AntiRiskConfig(
            max_requests_per_minute=args.max_requests_per_minute,
            min_delay_seconds=args.min_delay_seconds,
            max_delay_seconds=args.max_delay_seconds,
        )
    )
    profile_dir = Path(args.profile_dir)
    profile_dir.mkdir(parents=True, exist_ok=True)

    processed = 0
    run_total = args.max_records if args.max_records and args.max_records > 0 else len(tasks)
    if run_total > len(tasks):
        run_total = len(tasks)
    # Make stdout streaming-friendly even when the user forgets ``python3 -u``.
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass
    already_downloaded = state.count_downloaded()
    print(
        f"[start] {already_downloaded} already downloaded; "
        f"about to process up to {run_total} task(s) this run.",
        flush=True,
    )
    with sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            headless=False,
            accept_downloads=True,
        )
        page = context.pages[0] if context.pages else context.new_page()
        print(
            "Browser opened. Complete login/challenge manually if needed, then press Enter.",
            flush=True,
        )
        input()

        current_index = 0
        for task in tasks:
            current_index += 1
            if args.max_records and processed >= args.max_records:
                break
            if args.resume and state.should_skip(task.ep_register_id):
                _log_progress(
                    "skip (already in final state)",
                    downloaded=state.count_downloaded(),
                    total=run_total,
                    current_index=current_index,
                    current_label=task.ep_register_id,
                    current_total=run_total,
                )
                continue

            _log_progress(
                "start",
                downloaded=state.count_downloaded(),
                total=run_total,
                current_index=current_index,
                current_label=task.ep_register_id,
                current_total=run_total,
            )

            planner.wait_before_request()

            try:
                page.goto(task.url, wait_until="domcontentloaded", timeout=60000)
                page.wait_for_timeout(2500)
                content = page.content()
                content = recover_manual_challenge_if_needed(page, content)
                planner.assert_safe_response(content)

                candidates = extract_candidates_from_browser(page)
                selection = select_decision_document(candidates, task.ep_decision_date)
                if selection.status != "selected" or not selection.document:
                    state.mark_status(
                        task.ep_register_id,
                        task.ep_appln_nr,
                        task.ep_decision,
                        selection.status,
                        selection.reason,
                    )
                    _log_progress(
                        f"no decision PDF found ({selection.status})",
                        downloaded=state.count_downloaded(),
                        total=run_total,
                        current_index=current_index,
                        current_label=task.ep_register_id,
                        current_total=run_total,
                    )
                    processed += 1
                    planner.maybe_long_pause()
                    continue

                temp_path = download_selected_document(page, selection.document, out_dir)
                final_path = safe_pdf_filename(
                    out_dir=out_dir,
                    ep_register_id=task.ep_register_id,
                    decision_type=selection.decision_type or "decision",
                    document_date=selection.document.date,
                    title=selection.document.title,
                    document_id=selection.document.document_id,
                    source_path=temp_path,
                )
                if final_path.exists():
                    temp_path.unlink()
                else:
                    shutil.move(str(temp_path), str(final_path))
                digest = sha256_file(final_path)
                state.mark_downloaded(
                    task.ep_register_id,
                    task.ep_appln_nr,
                    task.ep_decision,
                    selection.document.title,
                    selection.decision_type or "",
                    str(final_path),
                    digest,
                    matched_date=selection.document.date,
                )
                append_manifest(
                    manifest_path,
                    {
                        "ep_register_id": task.ep_register_id,
                        "ep_appln_nr": task.ep_appln_nr,
                        "decision_expected": task.ep_decision,
                        "decision_date_expected": task.ep_decision_date,
                        "decision_type": selection.decision_type or "",
                        "document_title": selection.document.title,
                        "document_date": selection.document.date,
                        "file_path": str(final_path),
                        "sha256": digest,
                        "source_url": task.url,
                        "downloaded_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                    },
                )
                _log_progress(
                    f"downloaded {final_path.name}",
                    downloaded=state.count_downloaded(),
                    total=run_total,
                    current_index=current_index,
                    current_label=task.ep_register_id,
                    current_total=run_total,
                )
            except RegisterBlockedError:
                state.mark_status(
                    task.ep_register_id,
                    task.ep_appln_nr,
                    task.ep_decision,
                    "blocked",
                    "Protection/challenge/login state detected; manual recovery required.",
                )
                _log_progress(
                    "blocked (protection/login state); stopping run",
                    downloaded=state.count_downloaded(),
                    total=run_total,
                    current_index=current_index,
                    current_label=task.ep_register_id,
                    current_total=run_total,
                )
                context.close()
                raise
            except Exception as exc:
                state.mark_status(
                    task.ep_register_id,
                    task.ep_appln_nr,
                    task.ep_decision,
                    "retry",
                    repr(exc),
                )
                _log_progress(
                    f"failed: {type(exc).__name__}: {exc}",
                    downloaded=state.count_downloaded(),
                    total=run_total,
                    current_index=current_index,
                    current_label=task.ep_register_id,
                    current_total=run_total,
                )
            processed += 1
            planner.maybe_long_pause()

        _log_progress(
            "run finished",
            downloaded=state.count_downloaded(),
            total=run_total,
            current_index=max(current_index - 1, 0),
            current_label="-",
            current_total=run_total,
        )
        context.close()
    return 0


def run_validate_input(args: argparse.Namespace) -> int:
    tasks = load_tasks(Path(args.input))
    print(f"Loaded {len(tasks)} unique EPO Register tasks.")
    if tasks:
        print(f"First task: {tasks[0].ep_register_id} -> {tasks[0].url}")
    return 0


def _limit_tasks(tasks: List[DownloadTask], max_records: int) -> List[DownloadTask]:
    if max_records and max_records > 0:
        return tasks[:max_records]
    return tasks


def write_manual_queue(tasks: List[DownloadTask], queue_path: Path, html_path: Path) -> None:
    queue_path.parent.mkdir(parents=True, exist_ok=True)
    html_path.parent.mkdir(parents=True, exist_ok=True)
    fields = [
        "ep_register_id",
        "ep_appln_nr",
        "decision_expected",
        "decision_date_expected",
        "url",
        "manual_status",
        "downloaded_file",
        "notes",
    ]
    with queue_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for task in tasks:
            writer.writerow(
                {
                    "ep_register_id": task.ep_register_id,
                    "ep_appln_nr": task.ep_appln_nr,
                    "decision_expected": task.ep_decision,
                    "decision_date_expected": task.ep_decision_date,
                    "url": task.url,
                    "manual_status": "",
                    "downloaded_file": "",
                    "notes": "",
                }
            )

    rows = []
    for index, task in enumerate(tasks, start=1):
        url = html_lib.escape(task.url, quote=True)
        label = html_lib.escape(task.ep_register_id)
        rows.append(
            "<tr>"
            f"<td>{index}</td>"
            f"<td>{label}</td>"
            f"<td>{html_lib.escape(task.ep_decision_date)}</td>"
            f"<td><a href=\"{url}\" target=\"_blank\" rel=\"noreferrer\">open</a></td>"
            "</tr>"
        )
    html_text = "\n".join(
        [
            "<!doctype html>",
            "<meta charset=\"utf-8\">",
            "<title>EPO manual download queue</title>",
            "<h1>EPO manual download queue</h1>",
            "<p>Open this file in normal Chrome. Complete any site verification there, "
            "open each EPO link, and manually download the decision PDF into the PDF folder.</p>",
            f"<p>Queue CSV: {html_lib.escape(str(queue_path))}</p>",
            "<table border=\"1\" cellspacing=\"0\" cellpadding=\"6\">",
            "<thead><tr><th>#</th><th>EP</th><th>Expected date</th><th>Link</th></tr></thead>",
            "<tbody>",
            *rows,
            "</tbody>",
            "</table>",
        ]
    )
    html_path.write_text(html_text, encoding="utf-8")


def run_manual_queue(args: argparse.Namespace) -> int:
    tasks = _limit_tasks(load_tasks(Path(args.input)), args.max_records)
    queue_path = Path(args.manual_queue)
    html_path = Path(args.manual_html)
    write_manual_queue(tasks, queue_path, html_path)
    print(f"Wrote {len(tasks)} manual task(s):")
    print(f"  CSV: {queue_path}")
    print(f"  HTML: {html_path}")
    print("Open the HTML file in normal Chrome and download PDFs manually into PDF/.")
    return 0


def _manual_decision_type(decision_expected: str) -> str:
    text = decision_expected.strip().lower()
    if text in {"reject", "rejected", "refuse", "refused", "refusal"}:
        return "refuse"
    if text in {"grant", "granted", "allow", "allowed"}:
        return "grant"
    return "decision"


def _resolve_downloaded_file(downloaded_file: str, download_dir: Path) -> Path:
    source = Path(downloaded_file).expanduser()
    if source.is_absolute():
        return source
    return download_dir.expanduser() / source


def run_manual_import(args: argparse.Namespace) -> int:
    queue_path = Path(args.manual_queue)
    download_dir = Path(args.download_dir).expanduser()
    out_dir = Path(args.out)
    state = StateStore(Path(args.state))
    manifest_path = Path(args.manifest)
    imported = 0
    status_only = 0
    retry = 0
    failed = 0

    with queue_path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            ep_register_id = (row.get("ep_register_id") or "").strip().upper()
            ep_appln_nr = (row.get("ep_appln_nr") or "").strip()
            decision_expected = (row.get("decision_expected") or "").strip()
            decision_date = (row.get("decision_date_expected") or "").strip()
            source_url = (row.get("url") or "").strip()
            manual_status = (row.get("manual_status") or "").strip().lower()
            downloaded_file = (row.get("downloaded_file") or "").strip()
            notes = (row.get("notes") or "").strip()
            if not ep_register_id:
                continue

            if manual_status in {"not_found", "skipped", "ambiguous"} and not downloaded_file:
                state.mark_status(
                    ep_register_id=ep_register_id,
                    ep_appln_nr=ep_appln_nr,
                    decision_expected=decision_expected,
                    status=manual_status,
                    last_error=notes,
                    matched_date=decision_date,
                    decision_type=_manual_decision_type(decision_expected),
                )
                status_only += 1
                continue

            if not downloaded_file:
                state.mark_status(
                    ep_register_id=ep_register_id,
                    ep_appln_nr=ep_appln_nr,
                    decision_expected=decision_expected,
                    status="retry",
                    last_error="manual-import requires downloaded_file or final manual_status",
                )
                retry += 1
                continue

            source_path = _resolve_downloaded_file(downloaded_file, download_dir)
            if not source_path.exists():
                state.mark_status(
                    ep_register_id=ep_register_id,
                    ep_appln_nr=ep_appln_nr,
                    decision_expected=decision_expected,
                    status="retry",
                    last_error=f"Downloaded file not found: {source_path}",
                )
                retry += 1
                continue

            decision_type = _manual_decision_type(decision_expected)
            title = notes or "Manual imported decision PDF"
            try:
                final_path = safe_pdf_filename(
                    out_dir=out_dir,
                    ep_register_id=ep_register_id,
                    decision_type=decision_type,
                    document_date=decision_date,
                    title=title,
                    document_id="manual",
                    source_path=source_path,
                )
            except FileSafetyError as exc:
                state.mark_status(
                    ep_register_id=ep_register_id,
                    ep_appln_nr=ep_appln_nr,
                    decision_expected=decision_expected,
                    status="failed",
                    last_error=str(exc),
                )
                failed += 1
                continue

            if final_path.exists():
                if source_path.resolve() != final_path.resolve():
                    source_path.unlink()
            else:
                shutil.move(str(source_path), str(final_path))

            digest = sha256_file(final_path)
            state.mark_downloaded(
                ep_register_id=ep_register_id,
                ep_appln_nr=ep_appln_nr,
                decision_expected=decision_expected,
                title=title,
                decision_type=decision_type,
                file_path=str(final_path),
                sha256=digest,
                matched_date=decision_date,
            )
            append_manifest(
                manifest_path,
                {
                    "ep_register_id": ep_register_id,
                    "ep_appln_nr": ep_appln_nr,
                    "decision_expected": decision_expected,
                    "decision_date_expected": decision_date,
                    "decision_type": decision_type,
                    "document_title": title,
                    "file_path": str(final_path),
                    "sha256": digest,
                    "source_url": source_url,
                    "imported_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                },
            )
            imported += 1

    print(
        "Manual import finished: "
        f"{imported} imported, {status_only} status-only, {retry} retry, {failed} failed."
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Conservative EPO Register decision PDF downloader. "
            "Uses a human-operated browser session and stops on protection pages."
        )
    )
    parser.add_argument("--input", default="data/数据.csv")
    parser.add_argument("--out", default="PDF")
    parser.add_argument("--state", default="data/epo_download_state.sqlite")
    parser.add_argument("--manifest", default="data/epo_decision_manifest.jsonl")
    parser.add_argument("--manual-queue", default="结果/manual_download_queue.csv")
    parser.add_argument("--manual-html", default="结果/manual_download_queue.html")
    parser.add_argument("--download-dir", default="~/Downloads")
    parser.add_argument("--profile-dir", default="data/playwright-epo-profile")
    parser.add_argument("--resume", action="store_true", default=True)
    parser.add_argument("--max-records", type=int, default=0)
    parser.add_argument("--max-requests-per-minute", type=int, default=6)
    parser.add_argument("--min-delay-seconds", type=float, default=4.0)
    parser.add_argument("--max-delay-seconds", type=float, default=12.0)
    parser.add_argument(
        "--mode",
        choices=("validate-input", "browser", "manual-queue", "manual-import"),
        default="validate-input",
        help=(
            "Use validate-input for a no-network dry check; manual-queue writes "
            "offline links for normal Chrome; manual-import organizes manually "
            "downloaded PDFs; browser opens Playwright."
        ),
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.mode == "validate-input":
        return run_validate_input(args)
    if args.mode == "manual-queue":
        return run_manual_queue(args)
    if args.mode == "manual-import":
        return run_manual_import(args)
    return run_browser_download(args)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except RegisterBlockedError as exc:
        print(f"STOPPED: {exc}", file=sys.stderr)
        raise SystemExit(2)
