#!/usr/bin/env python3
import argparse
import base64
import csv
import contextlib
import os
import select
import signal
import shutil
import sys
import threading
import time
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Optional, Sequence
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.epo_decision_downloader import (  # noqa: E402
    AntiRiskConfig,
    DocumentCandidate,
    DocumentSelection,
    FileSafetyError,
    GuardedRequestPlanner,
    RegisterBlockedError,
    StateStore,
    append_manifest,
    detect_blocked_page,
    download_selected_document,
    extract_candidates_from_browser,
    load_tasks,
    recover_manual_challenge_if_needed,
    sanitize_part,
    select_decision_document,
    sha256_file,
)

DOWNLOAD_STATUS_COLUMN = "是否下载"
DOWNLOADED_STATUS = "已下载"
ERROR_REASON_COLUMN = "报错原因"


class TaskStallTimeout(TimeoutError):
    pass


@contextlib.contextmanager
def task_timeout(seconds: int):
    if seconds <= 0 or not hasattr(signal, "SIGINT"):
        yield
        return

    previous_handler = signal.getsignal(signal.SIGINT)
    timeout_signal = {"auto": False}

    def _handle_timeout(signum, frame):
        if timeout_signal["auto"]:
            raise TaskStallTimeout(f"task exceeded {seconds} seconds")
        raise KeyboardInterrupt

    def _interrupt_main():
        timeout_signal["auto"] = True
        os.kill(os.getpid(), signal.SIGINT)

    timer = threading.Timer(seconds, _interrupt_main)
    timer.daemon = True
    signal.signal(signal.SIGINT, _handle_timeout)
    timer.start()
    try:
        yield
    finally:
        timer.cancel()
        signal.signal(signal.SIGINT, previous_handler)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Patchright-based EPO Register decision PDF downloader. "
            "Runs tiny, human-assisted batches and stops on protection pages."
        )
    )
    parser.add_argument("--input", default="data/数据.csv")
    parser.add_argument("--out", default="PDF")
    parser.add_argument("--state", default="结果/patchright_state.sqlite")
    parser.add_argument("--manifest", default="结果/patchright_manifest.jsonl")
    parser.add_argument("--profile-dir", default="结果/patchright-profile")
    parser.add_argument("--debug-dir", default="结果/debug")
    parser.add_argument("--resume", action="store_true", default=True)
    parser.add_argument("--start-row", type=int, default=1)
    parser.add_argument("--max-records", type=int, default=0)
    parser.add_argument("--max-requests-per-minute", type=int, default=6)
    parser.add_argument("--min-delay-seconds", type=float, default=4.0)
    parser.add_argument("--max-delay-seconds", type=float, default=12.0)
    parser.add_argument("--task-timeout-seconds", type=int, default=120)
    parser.add_argument("--enter-timeout-seconds", type=int, default=10)
    parser.add_argument("--max-blocked-restarts", type=int, default=3)
    parser.add_argument("--restart-cooldown-seconds", type=float, default=30.0)
    parser.add_argument(
        "--restart-strategy",
        choices=("process", "context"),
        default="process",
    )
    parser.add_argument("--channel", default="chrome")
    parser.add_argument("--headless", action="store_true", default=False)
    return parser


def launch_patchright_context(playwright, args: argparse.Namespace):
    profile_dir = Path(args.profile_dir)
    profile_dir.mkdir(parents=True, exist_ok=True)
    launch_options = {
        "user_data_dir": str(profile_dir),
        "headless": args.headless,
        "no_viewport": True,
        "accept_downloads": True,
    }
    if args.channel and args.channel.lower() != "chromium":
        launch_options["channel"] = args.channel
    return playwright.chromium.launch_persistent_context(**launch_options)


def _expected_decision_type(value: str) -> str:
    text = value.strip().lower()
    if text in {"reject", "rejected", "refuse", "refused", "refusal"}:
        return "refuse"
    if text in {"grant", "granted", "allow", "allowed"}:
        return "grant"
    return ""


def select_patchright_document(
    candidates: Sequence[DocumentCandidate],
    expected_decision: str,
    expected_date: str,
) -> DocumentSelection:
    documents = select_patchright_documents(candidates, expected_decision, expected_date)
    if documents:
        expected_type = _expected_decision_type(expected_decision) or ""
        return DocumentSelection(
            status="selected",
            decision_type=expected_type or None,
            document=documents[0],
            reason="Selected first matching Patchright document",
        )

    return select_decision_document(candidates, expected_date)


def select_patchright_documents(
    candidates: Sequence[DocumentCandidate],
    expected_decision: str,
    expected_date: str,
) -> list[DocumentCandidate]:
    expected_type = _expected_decision_type(expected_decision)
    if expected_type:
        expected_terms = [expected_type]
        if expected_type == "refuse":
            expected_terms = [
                "refuse",
                "refused",
                "refusing",
                "refusal",
                "reject",
                "rejected",
                "rejecting",
                "rejection",
            ]
        typed_candidates = [
            candidate
            for candidate in candidates
            if any(term in candidate.title.strip().lower() for term in expected_terms)
            and "decision" in candidate.title.strip().lower()
        ]
        lowercase_examining_candidates = [
            candidate
            for candidate in typed_candidates
            if "examining division" in candidate.title
        ]
        if lowercase_examining_candidates:
            typed_candidates = lowercase_examining_candidates
        typed_selection = select_decision_document(typed_candidates, expected_date)
        if typed_selection.status == "selected":
            return [typed_selection.document] if typed_selection.document else []
        if typed_selection.status == "ambiguous":
            return typed_candidates

    selection = select_decision_document(candidates, expected_date)
    if selection.status == "selected" and selection.document:
        return [selection.document]
    return []


def summarize_candidates_for_error(candidates: Sequence[DocumentCandidate]) -> str:
    if not candidates:
        return "candidates: none parsed"
    snippets = []
    for candidate in candidates[:8]:
        parts = [
            part.strip()
            for part in (candidate.date, candidate.title)
            if part and part.strip()
        ]
        snippets.append(" | ".join(parts) or candidate.row_text[:120])
    suffix = "" if len(candidates) <= 8 else f"; +{len(candidates) - 8} more"
    return "candidates: " + "; ".join(snippets) + suffix


def recheck_patchright_documents(page, expected_decision: str, expected_date: str):
    try:
        page.wait_for_load_state("networkidle", timeout=10000)
    except Exception:
        pass
    page.wait_for_timeout(3000)
    candidates = extract_candidates_from_browser(page)
    selected_documents = select_patchright_documents(
        candidates,
        expected_decision,
        expected_date,
    )
    return candidates, selected_documents


def format_candidates_for_log(candidates: Sequence[DocumentCandidate]) -> str:
    lines = []
    for index, candidate in enumerate(candidates, start=1):
        lines.append(
            "  "
            f"{index}. date={candidate.date or '-'} "
            f"title={candidate.title or '-'} "
            f"href={candidate.href or '-'}"
        )
    return "\n".join(lines)


def _read_csv_rows(csv_path: Path):
    with csv_path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            return [], []
        return list(reader.fieldnames), list(reader)


def _write_csv_rows(csv_path: Path, fieldnames: Sequence[str], rows) -> None:
    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def ensure_csv_status_columns(csv_path: Path) -> None:
    fieldnames, rows = _read_csv_rows(csv_path)
    if not fieldnames:
        return
    changed = False
    for column in (DOWNLOAD_STATUS_COLUMN, ERROR_REASON_COLUMN):
        if column not in fieldnames:
            fieldnames.append(column)
            changed = True
        for row in rows:
            row.setdefault(column, "")
    if changed:
        _write_csv_rows(csv_path, fieldnames, rows)


def ensure_download_status_column(csv_path: Path) -> None:
    ensure_csv_status_columns(csv_path)


def _normalise_register_id(row) -> str:
    value = (row.get("ep_register_id") or "").strip().upper()
    if not value and row.get("ep_appln_nr"):
        value = f"EP{str(row.get('ep_appln_nr')).strip()}"
    if not value.startswith("EP") and value:
        value = f"EP{value}"
    return value


def mark_csv_downloaded(csv_path: Path, ep_register_id: str) -> None:
    fieldnames, rows = _read_csv_rows(csv_path)
    if not fieldnames:
        return
    for column in (DOWNLOAD_STATUS_COLUMN, ERROR_REASON_COLUMN):
        if column not in fieldnames:
            fieldnames.append(column)
    target = ep_register_id.strip().upper()
    for row in rows:
        row.setdefault(DOWNLOAD_STATUS_COLUMN, "")
        row.setdefault(ERROR_REASON_COLUMN, "")
        if _normalise_register_id(row) == target:
            row[DOWNLOAD_STATUS_COLUMN] = DOWNLOADED_STATUS
            row[ERROR_REASON_COLUMN] = ""
    _write_csv_rows(csv_path, fieldnames, rows)


def mark_csv_error(csv_path: Path, ep_register_id: str, reason: str) -> None:
    fieldnames, rows = _read_csv_rows(csv_path)
    if not fieldnames:
        return
    for column in (DOWNLOAD_STATUS_COLUMN, ERROR_REASON_COLUMN):
        if column not in fieldnames:
            fieldnames.append(column)
    target = ep_register_id.strip().upper()
    for row in rows:
        row.setdefault(DOWNLOAD_STATUS_COLUMN, "")
        row.setdefault(ERROR_REASON_COLUMN, "")
        if _normalise_register_id(row) == target:
            row[ERROR_REASON_COLUMN] = reason
    _write_csv_rows(csv_path, fieldnames, rows)


def load_csv_downloaded_ids(csv_path: Path) -> set[str]:
    fieldnames, rows = _read_csv_rows(csv_path)
    if not fieldnames or DOWNLOAD_STATUS_COLUMN not in fieldnames:
        return set()
    return {
        _normalise_register_id(row)
        for row in rows
        if (row.get(DOWNLOAD_STATUS_COLUMN) or "").strip() == DOWNLOADED_STATUS
    }


def load_csv_pending_ids(csv_path: Path) -> set[str]:
    fieldnames, rows = _read_csv_rows(csv_path)
    if not fieldnames:
        return set()
    if DOWNLOAD_STATUS_COLUMN not in fieldnames:
        return {_normalise_register_id(row) for row in rows if _normalise_register_id(row)}
    return {
        _normalise_register_id(row)
        for row in rows
        if _normalise_register_id(row)
        and (row.get(DOWNLOAD_STATUS_COLUMN) or "").strip() != DOWNLOADED_STATUS
    }


def load_csv_sequence_numbers(csv_path: Path) -> dict[str, int]:
    fieldnames, rows = _read_csv_rows(csv_path)
    if not fieldnames:
        return {}
    sequence_numbers = {}
    for sequence_number, row in enumerate(rows, start=1):
        register_id = _normalise_register_id(row)
        if register_id and register_id not in sequence_numbers:
            sequence_numbers[register_id] = sequence_number
    return sequence_numbers


def archive_dir_for_sequence(
    out_dir: Path,
    sequence_number: int,
    group_size: int = 100,
) -> Path:
    if sequence_number < 1:
        raise ValueError("sequence_number must be >= 1")
    start = ((sequence_number - 1) // group_size) * group_size + 1
    end = start + group_size - 1
    return out_dir / f"{start}-{end}"


def patchright_pdf_filename(
    out_dir: Path,
    sequence_number: int,
    ep_register_id: str,
    source_path: Path,
    document_number: int = 1,
    total_documents: int = 1,
) -> Path:
    with source_path.open("rb") as handle:
        header = handle.read(5)
    if header != b"%PDF-":
        raise ValueError(f"Downloaded file is not a PDF: {source_path}")

    archive_dir = archive_dir_for_sequence(out_dir, sequence_number)
    archive_dir.mkdir(parents=True, exist_ok=True)
    safe_register_id = sanitize_part(ep_register_id, 24)
    suffix = f"_{document_number}" if total_documents > 1 else ""
    return archive_dir / f"{sequence_number}_{safe_register_id}{suffix}.pdf"


def build_all_pages_pdf_url(document_href: str) -> str:
    return build_pdf_page_url(document_href, "all")


def build_pdf_page_url(document_href: str, page: str) -> str:
    parsed = urlparse(document_href)
    query = parse_qs(parsed.query)
    document_id = (query.get("documentId") or query.get("documentid") or [""])[0]
    app_number = (query.get("appnumber") or query.get("number") or [""])[0]
    if not document_id or not app_number:
        return ""
    pdf_query = urlencode(
        {
            "documentId": document_id,
            "appnumber": app_number,
            "showPdfPage": page,
            "proc": "",
        }
    )
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", pdf_query, ""))


def write_pdf_debug_artifact(
    debug_dir: Path,
    ep_register_id: str,
    document: DocumentCandidate,
    stage: str,
    url: str,
    status: str = "",
    headers: Optional[dict] = None,
    body: bytes = b"",
) -> Path:
    debug_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base = "_".join(
        part
        for part in (
            stamp,
            sanitize_part(ep_register_id, 24),
            sanitize_part(document.document_id or "document", 32),
            sanitize_part(stage, 24),
        )
        if part
    )
    meta_path = debug_dir / f"{base}.meta.txt"
    content_type = ""
    if headers:
        content_type = headers.get("content-type") or headers.get("Content-Type") or ""
    preview = body[:500].decode("utf-8", errors="replace") if body else ""
    meta_path.write_text(
        "\n".join(
            [
                f"ep_register_id: {ep_register_id}",
                f"stage: {stage}",
                f"title: {document.title}",
                f"document_id: {document.document_id}",
                f"url: {url}",
                f"status: {status}",
                f"content_type: {content_type}",
                f"body_bytes: {len(body)}",
                "",
                "body_preview:",
                preview,
            ]
        ),
        encoding="utf-8",
    )
    if body:
        suffix = ".html" if b"<html" in body[:2000].lower() else ".bin"
        (debug_dir / f"{base}{suffix}").write_bytes(body[:120000])
    return meta_path


def write_temp_pdf(out_dir: Path, document: DocumentCandidate, body: bytes) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    temp_path = out_dir / (
        f".tmp_{int(time.time())}_{sanitize_part(document.document_id or document.title, 40)}.pdf"
    )
    temp_path.write_bytes(body)
    return temp_path


def fetch_pdf_from_browser_page(
    page,
    pdf_url: str,
) -> dict:
    return page.evaluate(
        """async (url) => {
            try {
                const response = await fetch(url, {
                    credentials: "include",
                    cache: "no-store",
                });
                const buffer = await response.arrayBuffer();
                const bytes = new Uint8Array(buffer);
                let binary = "";
                const chunkSize = 0x8000;
                for (let i = 0; i < bytes.length; i += chunkSize) {
                    binary += String.fromCharCode.apply(
                        null,
                        bytes.subarray(i, i + chunkSize)
                    );
                }
                return {
                    ok: response.ok,
                    status: response.status,
                    contentType: response.headers.get("content-type") || "",
                    bodyBase64: btoa(binary),
                };
            } catch (error) {
                return {
                    ok: false,
                    status: "",
                    contentType: "",
                    bodyBase64: "",
                    error: String(error),
                };
            }
        }""",
        pdf_url,
    )


def download_patchright_document(
    page,
    document: DocumentCandidate,
    out_dir: Path,
    ep_register_id: str = "",
    debug_dir: Optional[Path] = None,
) -> Path:
    pdf_urls = []
    if document.href:
        pdf_urls = [
            build_pdf_page_url(document.href, page_number)
            for page_number in ("all", "1")
        ]
        pdf_urls = [url for url in pdf_urls if url]

    for pdf_url in pdf_urls:
        response = page.context.request.get(pdf_url, timeout=60000)
        body = response.body() if response and response.ok else b""
        if body.startswith(b"%PDF-"):
            return write_temp_pdf(out_dir, document, body)
        text = body[:12000].decode("utf-8", errors="ignore")
        if detect_blocked_page(text):
            raise RegisterBlockedError(
                "Protection page returned while requesting the selected document."
            )
        if debug_dir is not None:
            write_pdf_debug_artifact(
                debug_dir=debug_dir,
                ep_register_id=ep_register_id,
                document=document,
                stage=f"pdf_request_{parse_qs(urlparse(pdf_url).query).get('showPdfPage', [''])[0]}",
                url=pdf_url,
                status=str(getattr(response, "status", "")),
                headers=getattr(response, "headers", {}) if response else {},
                body=body,
            )

    try:
        return download_selected_document(page, document, out_dir)
    except FileSafetyError:
        for pdf_url in pdf_urls:
            result = fetch_pdf_from_browser_page(page, pdf_url)
            body = (
                base64.b64decode(result.get("bodyBase64") or "")
                if result.get("bodyBase64")
                else b""
            )
            if body.startswith(b"%PDF-"):
                return write_temp_pdf(out_dir, document, body)
            if debug_dir is not None:
                debug_body = body
                if result.get("error") and not debug_body:
                    debug_body = result["error"].encode("utf-8", errors="replace")
                write_pdf_debug_artifact(
                    debug_dir=debug_dir,
                    ep_register_id=ep_register_id,
                    document=document,
                    stage=(
                        "browser_fetch_"
                        f"{parse_qs(urlparse(pdf_url).query).get('showPdfPage', [''])[0]}"
                    ),
                    url=pdf_url,
                    status=str(result.get("status") or ""),
                    headers={"content-type": result.get("contentType") or ""},
                    body=debug_body,
                )
        if debug_dir is not None:
            content = page.content().encode("utf-8", errors="replace")
            write_pdf_debug_artifact(
                debug_dir=debug_dir,
                ep_register_id=ep_register_id,
                document=document,
                stage="browser_fallback",
                url=getattr(page, "url", "") or document.href,
                body=content,
            )
        raise


def _log(message: str) -> None:
    print(message, flush=True)


def restart_skip_path(args: argparse.Namespace) -> Path:
    return Path(args.state).with_suffix(".restart_skip")


def write_restart_skip(args: argparse.Namespace, ep_register_id: str) -> None:
    path = restart_skip_path(args)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(ep_register_id.strip().upper() + "\n", encoding="utf-8")


def consume_restart_skip(args: argparse.Namespace) -> str:
    path = restart_skip_path(args)
    if not path.exists():
        return ""
    value = path.read_text(encoding="utf-8").strip().upper()
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    return value


def restart_current_process(args: argparse.Namespace, ep_register_id: str, reason: str) -> None:
    write_restart_skip(args, ep_register_id)
    cooldown = getattr(args, "restart_cooldown_seconds", 30.0)
    _log(
        f"Process restart requested after {ep_register_id}: {reason}. "
        "The current EP will be skipped once after restart."
    )
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:
        pass
    if cooldown > 0:
        time.sleep(cooldown)
    os.execv(sys.executable, [sys.executable] + sys.argv)
    raise SystemExit(75)


def _import_patchright_sync():
    try:
        from patchright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError(
            "Patchright is required. Install with:\n"
            "  python3 -m pip install patchright\n"
            "  patchright install chrome"
        ) from exc
    return sync_playwright


def wait_for_enter(seconds: int, stdin=None) -> bool:
    stdin = stdin or sys.stdin
    if seconds <= 0:
        input()
        return True
    readable, _, _ = select.select([stdin], [], [], seconds)
    if not readable:
        return False
    stdin.readline()
    return True


def _open_patchright_page(playwright, args: argparse.Namespace, *, prompt: bool):
    context = launch_patchright_context(playwright, args)
    page = context.pages[0] if context.pages else context.new_page()
    if prompt:
        enter_timeout_seconds = getattr(args, "enter_timeout_seconds", 10)
        _log(
            "Patchright browser opened. Complete any challenge/login, then press Enter. "
            f"Auto-continues after {enter_timeout_seconds} seconds."
        )
        if wait_for_enter(enter_timeout_seconds):
            _log("Enter received; continuing.")
        else:
            _log("No Enter received; auto-continuing.")
    else:
        _log("Patchright browser restarted after timeout; continuing with saved profile.")
    return context, page


def run_patchright_download(args: argparse.Namespace) -> int:
    sync_playwright = _import_patchright_sync()
    input_path = Path(args.input)
    ensure_csv_status_columns(input_path)
    csv_downloaded_ids = load_csv_downloaded_ids(input_path)
    csv_pending_ids = load_csv_pending_ids(input_path)
    csv_sequence_numbers = load_csv_sequence_numbers(input_path)
    tasks = load_tasks(input_path)
    start_row = getattr(args, "start_row", 1)
    if start_row < 1:
        raise ValueError("--start-row must be >= 1")
    if start_row > 1:
        tasks = [
            task
            for task in tasks
            if csv_sequence_numbers.get(task.ep_register_id, 0) >= start_row
        ]
    if args.max_records and args.max_records > 0:
        tasks = tasks[: args.max_records]

    state = StateStore(Path(args.state))
    out_dir = Path(args.out)
    manifest_path = Path(args.manifest)
    debug_dir = Path(getattr(args, "debug_dir", "结果/debug"))
    planner = GuardedRequestPlanner(
        AntiRiskConfig(
            max_requests_per_minute=args.max_requests_per_minute,
            min_delay_seconds=args.min_delay_seconds,
            max_delay_seconds=args.max_delay_seconds,
        )
    )
    task_timeout_seconds = getattr(args, "task_timeout_seconds", 120)
    max_blocked_restarts = getattr(args, "max_blocked_restarts", 3)
    restart_cooldown_seconds = getattr(args, "restart_cooldown_seconds", 30.0)
    restart_strategy = getattr(args, "restart_strategy", "context")
    restart_skip_ep = consume_restart_skip(args)
    consecutive_blocked = 0

    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass

    _log(f"[start] Patchright batch size: {len(tasks)} task(s).")
    with sync_playwright() as playwright:
        context, page = _open_patchright_page(playwright, args, prompt=True)

        try:
            for index, task in enumerate(tasks, start=1):
                csv_sequence_number = csv_sequence_numbers.get(task.ep_register_id, index)
                if restart_skip_ep and task.ep_register_id == restart_skip_ep:
                    _log(
                        f"[{index}/{len(tasks)}] skip once after process restart "
                        f"{task.ep_register_id}"
                    )
                    restart_skip_ep = ""
                    continue
                if args.resume and task.ep_register_id in csv_downloaded_ids:
                    _log(f"[{index}/{len(tasks)}] skip (csv already downloaded) {task.ep_register_id}")
                    continue
                if (
                    args.resume
                    and task.ep_register_id not in csv_pending_ids
                    and state.should_skip(task.ep_register_id)
                ):
                    _log(f"[{index}/{len(tasks)}] skip final-state {task.ep_register_id}")
                    continue

                _log(f"[{index}/{len(tasks)}] fetching {task.ep_register_id}")
                planner.wait_before_request()
                try:
                    with task_timeout(task_timeout_seconds):
                        page.goto(task.url, wait_until="domcontentloaded", timeout=60000)
                        page.wait_for_timeout(2500)
                        content = page.content()
                        content = recover_manual_challenge_if_needed(page, content)
                        planner.assert_safe_response(content)

                        candidates = extract_candidates_from_browser(page)
                        selected_documents = select_patchright_documents(
                            candidates,
                            task.ep_decision,
                            task.ep_decision_date,
                        )
                        if not selected_documents:
                            candidates, selected_documents = recheck_patchright_documents(
                                page,
                                task.ep_decision,
                                task.ep_decision_date,
                            )
                        if not selected_documents:
                            consecutive_blocked = 0
                            selection = select_decision_document(candidates, task.ep_decision_date)
                            detailed_reason = (
                                f"{selection.reason}; {summarize_candidates_for_error(candidates)}"
                            )
                            state.mark_status(
                                task.ep_register_id,
                                task.ep_appln_nr,
                                task.ep_decision,
                                selection.status,
                                detailed_reason,
                            )
                            mark_csv_error(
                                input_path,
                                task.ep_register_id,
                                f"{selection.status}: {detailed_reason}",
                            )
                            _log(
                                f"[{index}/{len(tasks)}] {task.ep_register_id}: "
                                f"{selection.status} ({detailed_reason})"
                            )
                            if selection.status == "ambiguous":
                                _log(format_candidates_for_log(candidates))
                            planner.maybe_long_pause()
                            continue

                        decision_type = _expected_decision_type(task.ep_decision) or "decision"
                        downloaded_paths = []
                        total_documents = len(selected_documents)
                        for document_number, document in enumerate(selected_documents, start=1):
                            temp_path = download_patchright_document(
                                page,
                                document,
                                out_dir,
                                ep_register_id=task.ep_register_id,
                                debug_dir=debug_dir,
                            )
                            final_path = patchright_pdf_filename(
                                out_dir=out_dir,
                                sequence_number=csv_sequence_number,
                                ep_register_id=task.ep_register_id,
                                source_path=temp_path,
                                document_number=document_number,
                                total_documents=total_documents,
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
                                document.title,
                                decision_type,
                                str(final_path),
                                digest,
                                matched_date=document.date,
                            )
                            append_manifest(
                                manifest_path,
                                {
                                    "ep_register_id": task.ep_register_id,
                                    "ep_appln_nr": task.ep_appln_nr,
                                    "decision_expected": task.ep_decision,
                                    "decision_date_expected": task.ep_decision_date,
                                    "decision_type": decision_type,
                                    "document_title": document.title,
                                    "document_date": document.date,
                                    "document_number": str(document_number),
                                    "document_count": str(total_documents),
                                    "csv_sequence_number": str(csv_sequence_number),
                                    "file_path": str(final_path),
                                    "sha256": digest,
                                    "source_url": task.url,
                                    "document_url": document.href,
                                    "browser": "patchright",
                                    "downloaded_at": datetime.now(timezone.utc)
                                    .isoformat(timespec="seconds")
                                    .replace("+00:00", "Z"),
                                },
                            )
                            downloaded_paths.append(final_path)
                            _log(
                                f"[{index}/{len(tasks)}] downloaded "
                                f"{final_path} ({document_number}/{total_documents})"
                            )

                        if downloaded_paths:
                            consecutive_blocked = 0
                            mark_csv_downloaded(input_path, task.ep_register_id)
                        planner.maybe_long_pause()
                except TaskStallTimeout as exc:
                    error_message = f"timeout: {exc}; browser restarted"
                    state.mark_status(
                        task.ep_register_id,
                        task.ep_appln_nr,
                        task.ep_decision,
                        "retry",
                        error_message,
                    )
                    mark_csv_error(input_path, task.ep_register_id, error_message)
                    _log(f"[{index}/{len(tasks)}] {error_message}")
                    try:
                        context.close()
                    except Exception:
                        pass
                    if restart_strategy == "process":
                        restart_current_process(
                            args,
                            task.ep_register_id,
                            error_message,
                        )
                    context, page = _open_patchright_page(playwright, args, prompt=False)
                except RegisterBlockedError as exc:
                    consecutive_blocked += 1
                    error_message = f"blocked: {exc}"
                    state.mark_status(
                        task.ep_register_id,
                        task.ep_appln_nr,
                        task.ep_decision,
                        "retry",
                        error_message,
                    )
                    mark_csv_error(
                        input_path,
                        task.ep_register_id,
                        error_message,
                    )
                    if max_blocked_restarts >= 0 and consecutive_blocked > max_blocked_restarts:
                        _log(
                            f"[{index}/{len(tasks)}] blocked {consecutive_blocked} time(s); "
                            "stopping batch"
                        )
                        raise
                    _log(
                        f"[{index}/{len(tasks)}] blocked; restarting browser "
                        f"({consecutive_blocked}/{max_blocked_restarts})"
                    )
                    try:
                        context.close()
                    except Exception:
                        pass
                    if restart_strategy == "process":
                        restart_current_process(
                            args,
                            task.ep_register_id,
                            error_message,
                        )
                    if restart_cooldown_seconds > 0:
                        time.sleep(restart_cooldown_seconds)
                    context, page = _open_patchright_page(playwright, args, prompt=False)
                except Exception as exc:
                    consecutive_blocked = 0
                    error_message = f"{type(exc).__name__}: {exc}"
                    state.mark_status(
                        task.ep_register_id,
                        task.ep_appln_nr,
                        task.ep_decision,
                        "retry",
                        repr(exc),
                    )
                    mark_csv_error(input_path, task.ep_register_id, error_message)
                    _log(f"[{index}/{len(tasks)}] failed: {error_message}")
        finally:
            context.close()

    _log("[finish] Patchright batch finished.")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    return run_patchright_download(args)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except RegisterBlockedError as exc:
        print(f"STOPPED: {exc}", file=sys.stderr)
        raise SystemExit(2)
