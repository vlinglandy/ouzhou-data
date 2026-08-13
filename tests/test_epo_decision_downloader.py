import csv
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
import argparse
import io
import sys
import types
from contextlib import redirect_stdout
from unittest.mock import MagicMock, patch

from scripts.epo_decision_downloader import (
    AntiRiskConfig,
    CsvInputError,
    DocumentCandidate,
    FileSafetyError,
    GuardedRequestPlanner,
    RegisterBlockedError,
    StateStore,
    build_parser,
    build_register_url,
    detect_blocked_page,
    main,
    parse_doclist_html,
    load_tasks,
    safe_pdf_filename,
    select_decision_document,
)
from scripts.epo_decision_downloader import run_browser_download


class CsvTaskLoadingTests(unittest.TestCase):
    def test_load_tasks_fills_register_id_and_deduplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "data.csv"
            with csv_path.open("w", newline="", encoding="utf-8") as handle:
                writer = csv.DictWriter(
                    handle,
                    fieldnames=[
                        "ep_appln_nr",
                        "ep_register_id",
                        "ep_appln_id",
                        "inpadoc_family_id",
                        "ep_decision",
                        "ep_decision_date",
                        "ep_filing_date",
                    ],
                )
                writer.writeheader()
                writer.writerow({"ep_appln_nr": "10845057", "ep_decision": "reject"})
                writer.writerow(
                    {
                        "ep_appln_nr": "10845057",
                        "ep_register_id": "EP10845057",
                        "ep_decision": "reject",
                    }
                )

            tasks = load_tasks(csv_path)

        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0].ep_register_id, "EP10845057")
        self.assertEqual(tasks[0].url, build_register_url("EP10845057"))

    def test_load_tasks_requires_application_number(self):
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "data.csv"
            csv_path.write_text("ep_register_id,ep_decision\n,reject\n", encoding="utf-8")

            with self.assertRaises(CsvInputError):
                load_tasks(csv_path)


class DocumentSelectionTests(unittest.TestCase):
    def test_parse_doclist_html_extracts_decision_rows(self):
        html = """
        <table>
          <tr>
            <td>13.04.2016</td>
            <td><a href="/espacenet/application?documentId=DREF123&number=EP10845057&lng=en">
              Decision to refuse the application (examining division)
            </a></td>
          </tr>
          <tr>
            <td>01.01.2015</td>
            <td><a href="/foo?documentId=COMM1">Communication</a></td>
          </tr>
        </table>
        """

        docs = parse_doclist_html(html, "https://register.epo.org/application?number=EP10845057")

        self.assertEqual(len(docs), 2)
        self.assertEqual(
            docs[0].title,
            "Decision to refuse the application (examining division)",
        )
        self.assertEqual(docs[0].date, "13.04.2016")
        self.assertEqual(docs[0].document_id, "DREF123")
        self.assertEqual(
            docs[0].href,
            "https://register.epo.org/espacenet/application?documentId=DREF123&number=EP10845057&lng=en",
        )

    def test_parse_doclist_html_resolves_new_side_window_javascript_links(self):
        html = """
        <table>
          <tr>
            <td>25.01.2023</td>
            <td><a href="javascript:NewSideWindow('application?documentId=L7KGI9121ETO2CI&number=EP10841924&lng=en&npl=false',%20'L7KGI9121ETO2CI_EP10841924_en')">
              Decision to refuse the application
            </a></td>
          </tr>
        </table>
        """

        docs = parse_doclist_html(
            html,
            "https://register.epo.org/application?number=EP10841924&lng=en&tab=doclist",
        )

        self.assertEqual(
            docs[0].href,
            "https://register.epo.org/application?documentId=L7KGI9121ETO2CI&number=EP10841924&lng=en&npl=false",
        )
        self.assertEqual(docs[0].document_id, "L7KGI9121ETO2CI")

    def test_selects_strong_refuse_title(self):
        docs = [
            DocumentCandidate("Communication", "01.01.2016", "a1"),
            DocumentCandidate(
                "Decision to refuse the application (examining division)",
                "13.04.2016",
                "d1",
            ),
        ]

        selected = select_decision_document(docs, expected_date="13apr2016")

        self.assertEqual(selected.status, "selected")
        self.assertEqual(selected.document.document_id, "d1")
        self.assertEqual(selected.decision_type, "refuse")

    def test_selects_grant_variants_case_insensitively(self):
        docs = [
            DocumentCandidate("DECISION TO GRANT A EUROPEAN PATENT", "03.05.2022", "d2")
        ]

        selected = select_decision_document(docs, expected_date="")

        self.assertEqual(selected.status, "selected")
        self.assertEqual(selected.decision_type, "grant")

    def test_multiple_weak_candidates_without_date_are_ambiguous(self):
        docs = [
            DocumentCandidate("Decision refused after oral proceedings", "01.01.2020", "d1"),
            DocumentCandidate("Decision refusing application", "02.01.2020", "d2"),
        ]

        selected = select_decision_document(docs, expected_date="")

        self.assertEqual(selected.status, "ambiguous")
        self.assertIsNone(selected.document)


class AntiRiskTests(unittest.TestCase):
    def test_detects_cloudflare_and_register_rejections(self):
        self.assertEqual(
            detect_blocked_page("<html cf-mitigated='challenge'>Checking...</html>"),
            "cloudflare_challenge",
        )
        self.assertEqual(
            detect_blocked_page("RequestVolumeQuota RobotAbuse RestrictedRequest"),
            "register_rejection",
        )

    def test_guarded_planner_rejects_parallel_and_fast_settings(self):
        with self.assertRaises(RegisterBlockedError):
            GuardedRequestPlanner(AntiRiskConfig(max_requests_per_minute=12))

        with self.assertRaises(RegisterBlockedError):
            GuardedRequestPlanner(AntiRiskConfig(max_concurrency=2))

    def test_guarded_planner_blocks_on_challenge_html(self):
        planner = GuardedRequestPlanner(AntiRiskConfig(max_requests_per_minute=6))

        with self.assertRaises(RegisterBlockedError):
            planner.assert_safe_response("<html>cf-mitigated challenge</html>")


class FileAndStateTests(unittest.TestCase):
    def test_browser_mode_defaults_pdf_output_to_pdf_folder(self):
        args = build_parser().parse_args(["--mode", "browser"])

        self.assertEqual(args.out, "PDF")

    def test_safe_pdf_filename_rejects_non_pdf_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.pdf"
            path.write_bytes(b"<html>not pdf</html>")

            with self.assertRaises(FileSafetyError):
                safe_pdf_filename(
                    out_dir=Path(tmp),
                    ep_register_id="EP10845057",
                    decision_type="refuse",
                    document_date="13.04.2016",
                    title="Decision / refuse: application",
                    document_id="d1",
                    source_path=path,
                )

    def test_state_store_marks_downloaded_and_skips_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "state.sqlite"
            store = StateStore(db_path)
            store.mark_downloaded(
                ep_register_id="EP10845057",
                ep_appln_nr="10845057",
                decision_expected="reject",
                title="Decision to refuse the application",
                decision_type="refuse",
                file_path="/tmp/EP10845057.pdf",
                sha256="abc123",
            )

            self.assertTrue(store.should_skip("EP10845057"))
            with sqlite3.connect(db_path) as conn:
                status = conn.execute(
                    "select status from downloads where ep_register_id = ?",
                    ("EP10845057",),
               ).fetchone()[0]
            self.assertEqual(status, "downloaded")


class BrowserDownloadLoopTests(unittest.TestCase):
    """Regression: --max-records must cap the number of processed tasks.

    Previously run_browser_download had two consecutive ``for task in tasks``
    loops: the first printed ``start`` for every task without fetching
    anything, so the log raced past the limit (e.g. 9/5, 10/5) with
    ``0 downloaded``. After the fix a single loop both starts and fetches.
    """

    @staticmethod
    def _write_tasks_csv(csv_path: Path, count: int) -> None:
        fieldnames = [
            "ep_appln_nr",
            "ep_register_id",
            "ep_appln_id",
            "inpadoc_family_id",
            "ep_decision",
            "ep_decision_date",
            "ep_filing_date",
        ]
        with csv_path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames)
            writer.writeheader()
            for i in range(count):
                number = 10000000 + i
                writer.writerow(
                    {
                        "ep_appln_nr": str(number),
                        "ep_register_id": f"EP{number}",
                        "ep_appln_id": str(number),
                        "inpadoc_family_id": str(number),
                        "ep_decision": "reject",
                        "ep_decision_date": "2020-01-01",
                        "ep_filing_date": "2015-01-01",
                    }
                )

    def _install_fake_playwright(self, page: MagicMock) -> None:
        context = MagicMock()
        context.pages = [page]
        playwright_obj = MagicMock()
        playwright_obj.chromium.launch_persistent_context.return_value = context
        context_manager = MagicMock()
        context_manager.__enter__.return_value = playwright_obj
        context_manager.__exit__.return_value = False
        sync_api = types.ModuleType("playwright.sync_api")
        sync_api.sync_playwright = MagicMock(return_value=context_manager)
        playwright_mod = types.ModuleType("playwright")
        playwright_mod.sync_api = sync_api
        sys.modules["playwright"] = playwright_mod
        sys.modules["playwright.sync_api"] = sync_api
        self.addCleanup(sys.modules.pop, "playwright", None)
        self.addCleanup(sys.modules.pop, "playwright.sync_api", None)

    def test_max_records_limits_processed_tasks(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            csv_path = tmp / "data.csv"
            self._write_tasks_csv(csv_path, count=8)

            page = MagicMock()
            page.url = (
                "https://register.epo.org/application?number=EP10000000"
                "&lng=en&tab=doclist"
            )
            page.content.return_value = "<html><body></body></html>"
            self._install_fake_playwright(page)

            args = argparse.Namespace(
                input=str(csv_path),
                state=str(tmp / "state.sqlite"),
                out=str(tmp / "pdfs"),
                manifest=str(tmp / "manifest.jsonl"),
                profile_dir=str(tmp / "profile"),
                max_records=5,
                max_requests_per_minute=6,
                min_delay_seconds=4.0,
                max_delay_seconds=12.0,
                resume=True,
            )

            buf = io.StringIO()
            with patch("builtins.input", return_value=""), patch.object(
                GuardedRequestPlanner, "wait_before_request", lambda self: None
            ), patch.object(
                GuardedRequestPlanner, "maybe_long_pause", lambda self: None
            ), redirect_stdout(buf):
                rc = run_browser_download(args)

            output = buf.getvalue()
            start_lines = [
                line for line in output.splitlines() if "] start |" in line
            ]

        self.assertEqual(rc, 0)
        # CSV has 8 tasks but --max-records 5 must cap the run at 5 starts.
        self.assertEqual(len(start_lines), 5)
        # No 6th task should ever be started (the old double-loop bug).
        self.assertNotIn("(6/5)", output)
        self.assertIn("run finished", output)

    def test_cloudflare_challenge_allows_manual_recovery_before_blocking(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            csv_path = tmp / "data.csv"
            state_path = tmp / "state.sqlite"
            self._write_tasks_csv(csv_path, count=1)

            page = MagicMock()
            page.url = (
                "https://register.epo.org/application?number=EP10000000"
                "&lng=en&tab=doclist"
            )
            page.content.side_effect = [
                "<html cf-mitigated='challenge'>Checking...</html>",
                "<html><body>No decision documents here</body></html>",
                "<html><body>No decision documents here</body></html>",
            ]
            self._install_fake_playwright(page)

            args = argparse.Namespace(
                input=str(csv_path),
                state=str(state_path),
                out=str(tmp / "pdfs"),
                manifest=str(tmp / "manifest.jsonl"),
                profile_dir=str(tmp / "profile"),
                max_records=1,
                max_requests_per_minute=6,
                min_delay_seconds=4.0,
                max_delay_seconds=12.0,
                resume=True,
            )

            buf = io.StringIO()
            with patch("builtins.input", return_value="") as prompt, patch.object(
                GuardedRequestPlanner, "wait_before_request", lambda self: None
            ), patch.object(
                GuardedRequestPlanner, "maybe_long_pause", lambda self: None
            ), redirect_stdout(buf):
                rc = run_browser_download(args)

            with sqlite3.connect(state_path) as conn:
                status = conn.execute(
                    "select status from downloads where ep_register_id = ?",
                    ("EP10000000",),
                ).fetchone()[0]

        self.assertEqual(rc, 0)
        self.assertEqual(status, "not_found")
        self.assertEqual(prompt.call_count, 2)
        self.assertIn("Manual recovery required", buf.getvalue())


class ManualQueueTests(unittest.TestCase):
    @staticmethod
    def _write_tasks_csv(csv_path: Path, count: int) -> None:
        fieldnames = [
            "ep_appln_nr",
            "ep_register_id",
            "ep_appln_id",
            "inpadoc_family_id",
            "ep_decision",
            "ep_decision_date",
            "ep_filing_date",
        ]
        with csv_path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames)
            writer.writeheader()
            for i in range(count):
                number = 10845057 + i
                writer.writerow(
                    {
                        "ep_appln_nr": str(number),
                        "ep_register_id": f"EP{number}",
                        "ep_appln_id": str(number),
                        "inpadoc_family_id": str(number),
                        "ep_decision": "reject",
                        "ep_decision_date": "2020-01-01",
                        "ep_filing_date": "2015-01-01",
                    }
                )

    def test_manual_queue_writes_csv_and_html_for_normal_chrome(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            csv_path = tmp / "data.csv"
            queue_csv = tmp / "manual_queue.csv"
            queue_html = tmp / "manual_queue.html"
            self._write_tasks_csv(csv_path, count=3)

            rc = main(
                [
                    "--mode",
                    "manual-queue",
                    "--input",
                    str(csv_path),
                    "--manual-queue",
                    str(queue_csv),
                    "--manual-html",
                    str(queue_html),
                    "--max-records",
                    "2",
                ]
            )

            with queue_csv.open(newline="", encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle))
            html = queue_html.read_text(encoding="utf-8")

        self.assertEqual(rc, 0)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["ep_register_id"], "EP10845057")
        self.assertEqual(rows[0]["url"], build_register_url("EP10845057"))
        self.assertIn("Open this file in normal Chrome", html)
        self.assertIn("EP10845057", html)
        self.assertIn("target=\"_blank\"", html)

    @staticmethod
    def _write_manual_queue(queue_path: Path, rows) -> None:
        fieldnames = [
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
            writer = csv.DictWriter(handle, fieldnames=fieldnames)
            writer.writeheader()
            for row in rows:
                writer.writerow(row)

    def test_manual_import_moves_pdf_and_writes_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            downloads = tmp / "Downloads"
            out_dir = tmp / "PDF"
            queue_path = tmp / "manual_queue.csv"
            state_path = tmp / "state.sqlite"
            manifest_path = tmp / "manifest.jsonl"
            downloads.mkdir()
            source_pdf = downloads / "decision.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\nmanual")
            self._write_manual_queue(
                queue_path,
                [
                    {
                        "ep_register_id": "EP10845057",
                        "ep_appln_nr": "10845057",
                        "decision_expected": "reject",
                        "decision_date_expected": "13apr2016",
                        "url": build_register_url("EP10845057"),
                        "manual_status": "downloaded",
                        "downloaded_file": "decision.pdf",
                        "notes": "Decision to refuse the application",
                    }
                ],
            )

            rc = main(
                [
                    "--mode",
                    "manual-import",
                    "--manual-queue",
                    str(queue_path),
                    "--download-dir",
                    str(downloads),
                    "--out",
                    str(out_dir),
                    "--state",
                    str(state_path),
                    "--manifest",
                    str(manifest_path),
                ]
            )

            imported_files = list(out_dir.glob("*.pdf"))
            manifest = [
                json.loads(line)
                for line in manifest_path.read_text(encoding="utf-8").splitlines()
            ]
            with sqlite3.connect(state_path) as conn:
                status, file_path = conn.execute(
                    "select status, file_path from downloads where ep_register_id = ?",
                    ("EP10845057",),
                ).fetchone()

        self.assertEqual(rc, 0)
        self.assertEqual(len(imported_files), 1)
        self.assertFalse(source_pdf.exists())
        self.assertEqual(status, "downloaded")
        self.assertEqual(file_path, str(imported_files[0]))
        self.assertEqual(manifest[0]["ep_register_id"], "EP10845057")
        self.assertEqual(manifest[0]["source_url"], build_register_url("EP10845057"))
        self.assertEqual(manifest[0]["file_path"], str(imported_files[0]))
        self.assertIn("sha256", manifest[0])
        self.assertIn("imported_at", manifest[0])

    def test_manual_import_uses_absolute_downloaded_file_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            downloads = tmp / "Downloads"
            out_dir = tmp / "PDF"
            queue_path = tmp / "manual_queue.csv"
            state_path = tmp / "state.sqlite"
            manifest_path = tmp / "manifest.jsonl"
            downloads.mkdir()
            source_pdf = tmp / "absolute.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\nabsolute")
            self._write_manual_queue(
                queue_path,
                [
                    {
                        "ep_register_id": "EP10841924",
                        "ep_appln_nr": "10841924",
                        "decision_expected": "reject",
                        "decision_date_expected": "25jan2023",
                        "url": build_register_url("EP10841924"),
                        "manual_status": "downloaded",
                        "downloaded_file": str(source_pdf),
                        "notes": "",
                    }
                ],
            )

            rc = main(
                [
                    "--mode",
                    "manual-import",
                    "--manual-queue",
                    str(queue_path),
                    "--download-dir",
                    str(downloads),
                    "--out",
                    str(out_dir),
                    "--state",
                    str(state_path),
                    "--manifest",
                    str(manifest_path),
                ]
            )
            imported_files = list(out_dir.glob("*.pdf"))
            source_exists = source_pdf.exists()

        self.assertEqual(rc, 0)
        self.assertEqual(len(imported_files), 1)
        self.assertFalse(source_exists)

    def test_manual_import_marks_manual_statuses_and_bad_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            downloads = tmp / "Downloads"
            out_dir = tmp / "PDF"
            queue_path = tmp / "manual_queue.csv"
            state_path = tmp / "state.sqlite"
            manifest_path = tmp / "manifest.jsonl"
            downloads.mkdir()
            bad_file = downloads / "bad.pdf"
            bad_file.write_bytes(b"<html>not a pdf</html>")
            self._write_manual_queue(
                queue_path,
                [
                    {
                        "ep_register_id": "EP10843689",
                        "ep_appln_nr": "10843689",
                        "decision_expected": "reject",
                        "decision_date_expected": "10may2017",
                        "url": build_register_url("EP10843689"),
                        "manual_status": "not_found",
                        "downloaded_file": "",
                        "notes": "No decision row",
                    },
                    {
                        "ep_register_id": "EP10843711",
                        "ep_appln_nr": "10843711",
                        "decision_expected": "reject",
                        "decision_date_expected": "08aug2018",
                        "url": build_register_url("EP10843711"),
                        "manual_status": "downloaded",
                        "downloaded_file": "missing.pdf",
                        "notes": "",
                    },
                    {
                        "ep_register_id": "EP10838395",
                        "ep_appln_nr": "10838395",
                        "decision_expected": "reject",
                        "decision_date_expected": "24apr2019",
                        "url": build_register_url("EP10838395"),
                        "manual_status": "downloaded",
                        "downloaded_file": "bad.pdf",
                        "notes": "",
                    },
                ],
            )

            rc = main(
                [
                    "--mode",
                    "manual-import",
                    "--manual-queue",
                    str(queue_path),
                    "--download-dir",
                    str(downloads),
                    "--out",
                    str(out_dir),
                    "--state",
                    str(state_path),
                    "--manifest",
                    str(manifest_path),
                ]
            )

            with sqlite3.connect(state_path) as conn:
                rows = dict(
                    conn.execute(
                        "select ep_register_id, status from downloads order by ep_register_id"
                    ).fetchall()
                )
            bad_file_exists = bad_file.exists()
            manifest_exists = manifest_path.exists()

        self.assertEqual(rc, 0)
        self.assertEqual(rows["EP10843689"], "not_found")
        self.assertEqual(rows["EP10843711"], "retry")
        self.assertEqual(rows["EP10838395"], "failed")
        self.assertTrue(bad_file_exists)
        self.assertFalse(manifest_exists)


if __name__ == "__main__":
    unittest.main()
