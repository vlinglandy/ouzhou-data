import argparse
import base64
import csv
import io
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path
from contextlib import redirect_stdout
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from scripts.epo_decision_downloader import GuardedRequestPlanner, StateStore

from patchright_downloader import (
    build_parser,
    archive_dir_for_sequence,
    ensure_download_status_column,
    ensure_csv_status_columns,
    build_all_pages_pdf_url,
    build_pdf_page_url,
    download_patchright_document,
    write_pdf_debug_artifact,
    _import_patchright_sync,
    launch_patchright_context,
    patchright_pdf_filename,
    mark_csv_downloaded,
    mark_csv_error,
    load_csv_downloaded_ids,
    load_csv_sequence_numbers,
    consume_restart_skip,
    restart_current_process,
    restart_skip_path,
    TaskStallTimeout,
    task_timeout,
    wait_for_enter,
    select_patchright_document,
    select_patchright_documents,
    run_patchright_download,
)
from scripts.epo_decision_downloader import DocumentCandidate, FileSafetyError


class PatchrightParserTests(unittest.TestCase):
    def test_defaults_use_patchright_output_paths(self):
        args = build_parser().parse_args([])

        self.assertEqual(args.input, "data/数据.csv")
        self.assertEqual(args.out, "PDF")
        self.assertEqual(args.state, "结果/patchright_state.sqlite")
        self.assertEqual(args.manifest, "结果/patchright_manifest.jsonl")
        self.assertEqual(args.profile_dir, "结果/patchright-profile")
        self.assertEqual(args.debug_dir, "结果/debug")
        self.assertEqual(args.max_requests_per_minute, 6)
        self.assertEqual(args.max_records, 0)
        self.assertEqual(args.start_row, 1)
        self.assertEqual(args.task_timeout_seconds, 120)
        self.assertEqual(args.enter_timeout_seconds, 10)
        self.assertEqual(args.max_blocked_restarts, 3)
        self.assertEqual(args.restart_cooldown_seconds, 30)
        self.assertEqual(args.restart_strategy, "process")


class PatchrightLaunchTests(unittest.TestCase):
    def test_launch_uses_chrome_persistent_context_best_practice(self):
        chromium = MagicMock()
        playwright = types.SimpleNamespace(chromium=chromium)
        args = argparse.Namespace(
            profile_dir="结果/patchright-profile",
            headless=False,
            channel="chrome",
        )

        launch_patchright_context(playwright, args)

        chromium.launch_persistent_context.assert_called_once_with(
            user_data_dir="结果/patchright-profile",
            channel="chrome",
            headless=False,
            no_viewport=True,
            accept_downloads=True,
        )

    def test_launch_omits_channel_for_bundled_chromium(self):
        chromium = MagicMock()
        playwright = types.SimpleNamespace(chromium=chromium)
        args = argparse.Namespace(
            profile_dir="结果/patchright-profile",
            headless=False,
            channel="chromium",
        )

        launch_patchright_context(playwright, args)

        _, kwargs = chromium.launch_persistent_context.call_args
        self.assertNotIn("channel", kwargs)
        self.assertTrue(kwargs["accept_downloads"])

    def test_missing_patchright_dependency_reports_install_commands(self):
        real_import = __import__

        def fake_import(name, *args, **kwargs):
            if name == "patchright.sync_api":
                raise ImportError("missing patchright")
            return real_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=fake_import):
            with self.assertRaisesRegex(RuntimeError, "pip install patchright"):
                _import_patchright_sync()


class PatchrightSelectionTests(unittest.TestCase):
    def test_expected_reject_filters_out_grant_candidates(self):
        selected = select_patchright_document(
            [
                DocumentCandidate(
                    "Decision to grant a European patent", "13.04.2016", "grant"
                ),
                DocumentCandidate(
                    "Decision to refuse the application", "13.04.2016", "refuse"
                ),
            ],
            expected_decision="reject",
            expected_date="13apr2016",
        )

        self.assertEqual(selected.status, "selected")
        self.assertEqual(selected.decision_type, "refuse")
        self.assertEqual(selected.document.document_id, "refuse")

    def test_expected_reject_prefers_lowercase_examining_division_candidate(self):
        selected = select_patchright_document(
            [
                DocumentCandidate(
                    "Decision to refuse the application (Examining Division)",
                    "24.11.2015",
                    "first",
                ),
                DocumentCandidate(
                    "Decision to refuse the application (examining division)",
                    "24.11.2015",
                    "second",
                ),
            ],
            expected_decision="reject",
            expected_date="13apr2016",
        )

        self.assertEqual(selected.status, "selected")
        self.assertEqual(selected.document.document_id, "second")

    def test_expected_reject_returns_only_lowercase_examining_division_candidate(self):
        selected = select_patchright_documents(
            [
                DocumentCandidate(
                    "Decision to refuse the application (Examining Division)",
                    "24.11.2015",
                    "first",
                ),
                DocumentCandidate(
                    "Decision to refuse the application (examining division)",
                    "24.11.2015",
                    "second",
                ),
                DocumentCandidate("Grounds for the decision (Annex)", "24.11.2015", "annex"),
            ],
            expected_decision="reject",
            expected_date="13apr2016",
        )

        self.assertEqual([doc.document_id for doc in selected], ["second"])

    def test_expected_reject_accepts_reject_title_variant(self):
        selected = select_patchright_document(
            [
                DocumentCandidate(
                    "Decision to reject the application (examining division)",
                    "24.11.2015",
                    "reject-title",
                ),
            ],
            expected_decision="reject",
            expected_date="24nov2015",
        )

        self.assertEqual(selected.status, "selected")
        self.assertEqual(selected.document.document_id, "reject-title")

    def test_expected_grant_prefers_european_patent_title(self):
        selected = select_patchright_documents(
            [
                DocumentCandidate(
                    "Decision to grant supplementary protection",
                    "03.07.2013",
                    "wrong-grant",
                ),
                DocumentCandidate(
                    "Decision to grant a European patent",
                    "03.07.2013",
                    "grant-patent",
                ),
            ],
            expected_decision="grant",
            expected_date="03jul2013",
        )

        self.assertEqual([doc.document_id for doc in selected], ["grant-patent"])

    def test_expected_grant_accepts_other_grant_decision_titles(self):
        selected = select_patchright_documents(
            [
                DocumentCandidate(
                    "Decision to grant supplementary protection",
                    "03.07.2013",
                    "wrong-grant",
                ),
            ],
            expected_decision="grant",
            expected_date="03jul2013",
        )

        self.assertEqual([doc.document_id for doc in selected], ["wrong-grant"])


class PatchrightCsvAndFilenameTests(unittest.TestCase):
    def test_ensure_column_and_mark_downloaded(self):
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "data.csv"
            csv_path.write_text(
                "ep_register_id,ep_appln_nr\nEP1,1\nEP2,2\n",
                encoding="utf-8",
            )

            ensure_download_status_column(csv_path)
            mark_csv_downloaded(csv_path, "EP2")

            with csv_path.open(newline="", encoding="utf-8-sig") as handle:
                rows = list(csv.DictReader(handle))

        self.assertIn("是否下载", rows[0])
        self.assertEqual(rows[0]["是否下载"], "")
        self.assertEqual(rows[1]["是否下载"], "已下载")

    def test_ensure_status_columns_and_mark_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "data.csv"
            csv_path.write_text(
                "ep_register_id,ep_appln_nr\nEP1,1\nEP2,2\n",
                encoding="utf-8",
            )

            ensure_csv_status_columns(csv_path)
            mark_csv_error(csv_path, "EP1", "FileSafetyError: no PDF response")

            with csv_path.open(newline="", encoding="utf-8-sig") as handle:
                rows = list(csv.DictReader(handle))

        self.assertIn("是否下载", rows[0])
        self.assertIn("报错原因", rows[0])
        self.assertEqual(rows[0]["是否下载"], "")
        self.assertEqual(rows[0]["报错原因"], "FileSafetyError: no PDF response")
        self.assertEqual(rows[1]["报错原因"], "")

    def test_mark_downloaded_clears_previous_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "data.csv"
            csv_path.write_text(
                "ep_register_id,ep_appln_nr,是否下载,报错原因\nEP1,1,,old error\n",
                encoding="utf-8",
            )

            mark_csv_downloaded(csv_path, "EP1")

            with csv_path.open(newline="", encoding="utf-8-sig") as handle:
                row = next(csv.DictReader(handle))

        self.assertEqual(row["是否下载"], "已下载")
        self.assertEqual(row["报错原因"], "")

    def test_load_csv_downloaded_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "data.csv"
            csv_path.write_text(
                "ep_register_id,ep_appln_nr,是否下载\n"
                "EP1,1,已下载\n"
                "EP2,2,\n",
                encoding="utf-8",
            )

            downloaded = load_csv_downloaded_ids(csv_path)

        self.assertEqual(downloaded, {"EP1"})

    def test_load_csv_sequence_numbers_uses_data_row_number(self):
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "data.csv"
            csv_path.write_text(
                "ep_register_id,ep_appln_nr\n"
                "EP1,1\n"
                "EP2,2\n"
                "EP3,3\n",
                encoding="utf-8",
            )

            sequence_numbers = load_csv_sequence_numbers(csv_path)

        self.assertEqual(sequence_numbers["EP1"], 1)
        self.assertEqual(sequence_numbers["EP3"], 3)

    def test_patchright_pdf_filename_uses_sequence_and_register_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.pdf"
            source.write_bytes(b"%PDF-1.4\nbody")

            final_path = patchright_pdf_filename(
                out_dir=Path(tmp) / "PDF",
                sequence_number=1,
                ep_register_id="EP10845057",
                source_path=source,
            )

        self.assertEqual(final_path, Path(tmp) / "PDF" / "1-100" / "1_EP10845057.pdf")

    def test_patchright_pdf_filename_adds_document_number_for_duplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.pdf"
            source.write_bytes(b"%PDF-1.4\nbody")

            final_path = patchright_pdf_filename(
                out_dir=Path(tmp) / "PDF",
                sequence_number=1,
                ep_register_id="EP10845057",
                source_path=source,
                document_number=2,
                total_documents=2,
            )

        self.assertEqual(
            final_path,
            Path(tmp) / "PDF" / "1-100" / "1_EP10845057_2.pdf",
        )

    def test_archive_dir_groups_every_hundred_sequence_numbers(self):
        out_dir = Path("PDF")

        self.assertEqual(archive_dir_for_sequence(out_dir, 1), Path("PDF/1-100"))
        self.assertEqual(archive_dir_for_sequence(out_dir, 100), Path("PDF/1-100"))
        self.assertEqual(archive_dir_for_sequence(out_dir, 101), Path("PDF/101-200"))
        self.assertEqual(archive_dir_for_sequence(out_dir, 4512), Path("PDF/4501-4600"))


class PatchrightTimeoutTests(unittest.TestCase):
    def test_task_timeout_raises_after_deadline(self):
        with self.assertRaises(TaskStallTimeout):
            with task_timeout(1):
                import time

                time.sleep(2)

    def test_wait_for_enter_continues_after_timeout(self):
        fake_stdin = io.StringIO("")

        with patch("select.select", return_value=([], [], [])) as select_call:
            self.assertFalse(wait_for_enter(10, stdin=fake_stdin))

        select_call.assert_called_once_with([fake_stdin], [], [], 10)

    def test_wait_for_enter_returns_true_when_input_available(self):
        fake_stdin = io.StringIO("\n")

        with patch("select.select", return_value=([fake_stdin], [], [])):
            self.assertTrue(wait_for_enter(10, stdin=fake_stdin))

    def test_process_restart_writes_skip_marker_before_exec(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = argparse.Namespace(
                state=str(Path(tmp) / "state.sqlite"),
                restart_cooldown_seconds=0,
            )

            with patch("os.execv", side_effect=SystemExit(75)) as execv:
                with self.assertRaises(SystemExit):
                    restart_current_process(args, "EP10000000", "timeout")

            self.assertEqual(
                restart_skip_path(args).read_text(encoding="utf-8").strip(),
                "EP10000000",
            )
            execv.assert_called_once()

    def test_restart_skip_marker_is_consumed_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = argparse.Namespace(state=str(Path(tmp) / "state.sqlite"))
            restart_skip_path(args).parent.mkdir(parents=True, exist_ok=True)
            restart_skip_path(args).write_text("EP10000000\n", encoding="utf-8")

            self.assertEqual(consume_restart_skip(args), "EP10000000")
            self.assertEqual(consume_restart_skip(args), "")


class PatchrightPdfDownloadTests(unittest.TestCase):
    def test_builds_all_pages_pdf_url_from_document_href(self):
        url = build_all_pages_pdf_url(
            "https://register.epo.org/application?documentId=EX951IP10604DSU&number=EP10845057&lng=en&npl=false"
        )

        self.assertEqual(
            url,
            "https://register.epo.org/application?documentId=EX951IP10604DSU&appnumber=EP10845057&showPdfPage=all&proc=",
        )

    def test_builds_single_page_pdf_url_from_document_href(self):
        url = build_pdf_page_url(
            "https://register.epo.org/application?documentId=E069PXOQ3697DSU&number=EP15710912&lng=en&npl=false",
            "1",
        )

        self.assertEqual(
            url,
            "https://register.epo.org/application?documentId=E069PXOQ3697DSU&appnumber=EP15710912&showPdfPage=1&proc=",
        )

    def test_download_patchright_document_writes_pdf_from_context_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            response = MagicMock()
            response.ok = True
            response.body.return_value = b"%PDF-1.4\nbody"
            response.headers = {"content-type": "application/pdf"}
            page = MagicMock()
            page.context.request.get.return_value = response
            doc = DocumentCandidate(
                "Decision to refuse the application",
                "24.11.2015",
                "doc1",
                "https://register.epo.org/application?documentId=EX951IP10604DSU&number=EP10845057&lng=en&npl=false",
            )

            path = download_patchright_document(page, doc, Path(tmp))

        self.assertTrue(path.name.endswith(".pdf"))
        page.context.request.get.assert_called_once_with(
            "https://register.epo.org/application?documentId=EX951IP10604DSU&appnumber=EP10845057&showPdfPage=all&proc=",
            timeout=60000,
        )

    def test_download_patchright_document_falls_back_to_first_pdf_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            viewer_response = MagicMock()
            viewer_response.ok = True
            viewer_response.status = 200
            viewer_response.body.return_value = b"<html><title>Register Plus PDF viewer</title></html>"
            viewer_response.headers = {"content-type": "text/html"}
            pdf_response = MagicMock()
            pdf_response.ok = True
            pdf_response.status = 200
            pdf_response.body.return_value = b"%PDF-1.4\nbody"
            pdf_response.headers = {"content-type": "application/pdf"}
            page = MagicMock()
            page.context.request.get.side_effect = [viewer_response, pdf_response]
            doc = DocumentCandidate(
                "Decision to grant a European patent",
                "24.11.2015",
                "doc1",
                "https://register.epo.org/application?documentId=E069PXOQ3697DSU&number=EP15710912&lng=en&npl=false",
            )

            path = download_patchright_document(page, doc, Path(tmp))

        self.assertTrue(path.name.endswith(".pdf"))
        self.assertEqual(page.context.request.get.call_count, 2)

    def test_download_patchright_document_fetches_pdf_from_browser_after_403(self):
        with tempfile.TemporaryDirectory() as tmp:
            forbidden = MagicMock()
            forbidden.ok = False
            forbidden.status = 403
            forbidden.body.return_value = b""
            forbidden.headers = {"content-type": "text/plain"}
            page = MagicMock()
            page.context.request.get.return_value = forbidden
            page.goto.return_value = MagicMock(ok=True, body=MagicMock(return_value=b""))
            page.content.return_value = "<html><title>Register Plus PDF viewer</title></html>"
            page.evaluate.return_value = {
                "ok": True,
                "status": 200,
                "contentType": "application/pdf",
                "bodyBase64": base64.b64encode(b"%PDF-1.4\nbody").decode("ascii"),
            }
            doc = DocumentCandidate(
                "Decision to grant a European patent",
                "24.11.2015",
                "doc1",
                "https://register.epo.org/application?documentId=E069PXOQ3697DSU&number=EP15710912&lng=en&npl=false",
            )

            with patch(
                "patchright_downloader.download_selected_document",
                side_effect=FileSafetyError("no PDF"),
            ):
                path = download_patchright_document(page, doc, Path(tmp))

            self.assertTrue(path.name.endswith(".pdf"))
            self.assertTrue(path.read_bytes().startswith(b"%PDF-"))
            page.evaluate.assert_called()

    def test_non_pdf_response_writes_debug_artifact_before_fallback_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            response = MagicMock()
            response.ok = True
            response.status = 200
            response.body.return_value = b"<html><title>Not PDF</title></html>"
            response.headers = {"content-type": "text/html"}
            page = MagicMock()
            page.context.request.get.return_value = response
            page.goto.return_value = response
            page.content.return_value = "<html><title>Fallback</title></html>"
            doc = DocumentCandidate(
                "Decision to grant a European patent",
                "24.11.2015",
                "doc1",
                "https://register.epo.org/application?documentId=DOC1&number=EP10000000&lng=en&npl=false",
            )

            with self.assertRaises(Exception):
                download_patchright_document(
                    page,
                    doc,
                    tmp / "pdfs",
                    ep_register_id="EP10000000",
                    debug_dir=tmp / "debug",
            )

            debug_files = sorted((tmp / "debug").glob("*.meta.txt"))
            self.assertTrue(debug_files)
            self.assertIn("EP10000000", debug_files[0].read_text(encoding="utf-8"))

    def test_write_pdf_debug_artifact_records_response_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_pdf_debug_artifact(
                Path(tmp),
                "EP10000000",
                DocumentCandidate("Decision", "", "doc1"),
                "all_pages_request",
                "https://register.epo.org/application?documentId=DOC1",
                status="403",
                headers={"content-type": "text/html"},
                body=b"<html>challenge</html>",
            )

            meta = path.read_text(encoding="utf-8")

        self.assertIn("status: 403", meta)
        self.assertIn("content_type: text/html", meta)
        self.assertIn("body_preview:", meta)


class PatchrightDownloadLoopTests(unittest.TestCase):
    @staticmethod
    def _write_tasks_csv(csv_path: Path) -> None:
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
            writer.writerow(
                {
                    "ep_appln_nr": "10000000",
                    "ep_register_id": "EP10000000",
                    "ep_appln_id": "10000000",
                    "inpadoc_family_id": "10000000",
                    "ep_decision": "reject",
                    "ep_decision_date": "2020-01-01",
                    "ep_filing_date": "2015-01-01",
                }
            )

    def _install_fake_patchright(self, page: MagicMock) -> None:
        context = MagicMock()
        context.pages = [page]
        playwright_obj = MagicMock()
        playwright_obj.chromium.launch_persistent_context.return_value = context
        context_manager = MagicMock()
        context_manager.__enter__.return_value = playwright_obj
        context_manager.__exit__.return_value = False
        sync_api = types.ModuleType("patchright.sync_api")
        sync_api.sync_playwright = MagicMock(return_value=context_manager)
        patchright_mod = types.ModuleType("patchright")
        patchright_mod.sync_api = sync_api
        sys.modules["patchright"] = patchright_mod
        sys.modules["patchright.sync_api"] = sync_api
        self.addCleanup(sys.modules.pop, "patchright", None)
        self.addCleanup(sys.modules.pop, "patchright.sync_api", None)

    def test_cloudflare_challenge_allows_manual_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            csv_path = tmp / "data.csv"
            state_path = tmp / "state.sqlite"
            self._write_tasks_csv(csv_path)

            page = MagicMock()
            page.url = (
                "https://register.epo.org/application?number=EP10000000"
                "&lng=en&tab=doclist"
            )
            page.content.side_effect = [
                "<html cf-mitigated='challenge'>Checking...</html>",
                "<html><body>No decision documents here</body></html>",
                "<html><body>No decision documents here</body></html>",
                "<html><body>No decision documents here</body></html>",
            ]
            self._install_fake_patchright(page)

            args = argparse.Namespace(
                input=str(csv_path),
                state=str(state_path),
                out=str(tmp / "pdfs"),
                manifest=str(tmp / "manifest.jsonl"),
                profile_dir=str(tmp / "profile"),
                channel="chrome",
                headless=False,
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
                rc = run_patchright_download(args)

            with sqlite3.connect(state_path) as conn:
                status = conn.execute(
                    "select status from downloads where ep_register_id = ?",
                    ("EP10000000",),
                ).fetchone()[0]

        self.assertEqual(rc, 0)
        self.assertEqual(status, "not_found")
        self.assertEqual(prompt.call_count, 1)
        self.assertIn("Manual recovery required", buf.getvalue())

    def test_csv_downloaded_rows_are_skipped_even_with_empty_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            csv_path = tmp / "data.csv"
            csv_path.write_text(
                "ep_appln_nr,ep_register_id,ep_appln_id,inpadoc_family_id,"
                "ep_decision,ep_decision_date,ep_filing_date,是否下载\n"
                "10000000,EP10000000,10000000,10000000,reject,2020-01-01,2015-01-01,已下载\n",
                encoding="utf-8",
            )

            page = MagicMock()
            self._install_fake_patchright(page)

            args = argparse.Namespace(
                input=str(csv_path),
                state=str(tmp / "state.sqlite"),
                out=str(tmp / "pdfs"),
                manifest=str(tmp / "manifest.jsonl"),
                profile_dir=str(tmp / "profile"),
                channel="chrome",
                headless=False,
                max_records=1,
                max_requests_per_minute=6,
                min_delay_seconds=4.0,
                max_delay_seconds=12.0,
                resume=True,
            )

            buf = io.StringIO()
            with patch("builtins.input", return_value=""), patch.object(
                GuardedRequestPlanner, "wait_before_request", lambda self: None
            ), redirect_stdout(buf):
                rc = run_patchright_download(args)

        self.assertEqual(rc, 0)
        page.goto.assert_not_called()
        self.assertIn("skip (csv already downloaded)", buf.getvalue())

    def test_csv_not_downloaded_retries_even_with_final_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            csv_path = tmp / "data.csv"
            state_path = tmp / "state.sqlite"
            self._write_tasks_csv(csv_path)
            StateStore(state_path).mark_status(
                "EP10000000",
                "10000000",
                "reject",
                "not_found",
                "old not_found",
            )

            page = MagicMock()
            page.url = (
                "https://register.epo.org/application?number=EP10000000"
                "&lng=en&tab=doclist"
            )
            page.content.return_value = "<html><body>No decision documents here</body></html>"
            self._install_fake_patchright(page)

            args = argparse.Namespace(
                input=str(csv_path),
                state=str(state_path),
                out=str(tmp / "pdfs"),
                manifest=str(tmp / "manifest.jsonl"),
                profile_dir=str(tmp / "profile"),
                channel="chrome",
                headless=False,
                max_records=1,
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
                rc = run_patchright_download(args)

        self.assertEqual(rc, 0)
        page.goto.assert_called_once()
        self.assertNotIn("skip final-state", buf.getvalue())

    def test_filename_uses_csv_row_number_after_skipped_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            csv_path = tmp / "data.csv"
            csv_path.write_text(
                "ep_appln_nr,ep_register_id,ep_appln_id,inpadoc_family_id,"
                "ep_decision,ep_decision_date,ep_filing_date,是否下载\n"
                "10000000,EP10000000,10000000,10000000,reject,2020-01-01,2015-01-01,已下载\n"
                "10000001,EP10000001,10000001,10000001,reject,2020-01-01,2015-01-01,\n",
                encoding="utf-8",
            )

            response = MagicMock()
            response.ok = True
            response.body.return_value = b"%PDF-1.4\nbody"
            response.headers = {"content-type": "application/pdf"}
            page = MagicMock()
            page.url = (
                "https://register.epo.org/application?number=EP10000001"
                "&lng=en&tab=doclist"
            )
            page.content.return_value = """
            <table>
              <tr>
                <td>01.01.2020</td>
                <td><a href="/application?documentId=D2&number=EP10000001&lng=en&npl=false">
                  Decision to refuse the application (examining division)
                </a></td>
              </tr>
            </table>
            """
            page.context.request.get.return_value = response
            self._install_fake_patchright(page)

            args = argparse.Namespace(
                input=str(csv_path),
                state=str(tmp / "state.sqlite"),
                out=str(tmp / "PDF"),
                manifest=str(tmp / "manifest.jsonl"),
                profile_dir=str(tmp / "profile"),
                channel="chrome",
                headless=False,
                max_records=0,
                max_requests_per_minute=6,
                min_delay_seconds=4.0,
                max_delay_seconds=12.0,
                resume=True,
            )

            with patch("builtins.input", return_value=""), patch.object(
                GuardedRequestPlanner, "wait_before_request", lambda self: None
            ), patch.object(
                GuardedRequestPlanner, "maybe_long_pause", lambda self: None
            ):
                rc = run_patchright_download(args)

            self.assertEqual(rc, 0)
            self.assertTrue((tmp / "PDF" / "1-100" / "2_EP10000001.pdf").exists())
            self.assertFalse((tmp / "PDF" / "1-100" / "1_EP10000001.pdf").exists())

    def test_start_row_processes_from_csv_data_row_number(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            csv_path = tmp / "data.csv"
            csv_path.write_text(
                "ep_appln_nr,ep_register_id,ep_appln_id,inpadoc_family_id,"
                "ep_decision,ep_decision_date,ep_filing_date\n"
                "10000000,EP10000000,10000000,10000000,reject,2020-01-01,2015-01-01\n"
                "10000001,EP10000001,10000001,10000001,reject,2020-01-01,2015-01-01\n"
                "10000002,EP10000002,10000002,10000002,reject,2020-01-01,2015-01-01\n",
                encoding="utf-8",
            )

            response = MagicMock()
            response.ok = True
            response.body.return_value = b"%PDF-1.4\nbody"
            response.headers = {"content-type": "application/pdf"}
            page = MagicMock()
            page.url = (
                "https://register.epo.org/application?number=EP10000002"
                "&lng=en&tab=doclist"
            )
            page.content.return_value = """
            <table>
              <tr>
                <td>01.01.2020</td>
                <td><a href="/application?documentId=D3&number=EP10000002&lng=en&npl=false">
                  Decision to refuse the application (examining division)
                </a></td>
              </tr>
            </table>
            """
            page.context.request.get.return_value = response
            self._install_fake_patchright(page)

            args = argparse.Namespace(
                input=str(csv_path),
                state=str(tmp / "state.sqlite"),
                out=str(tmp / "PDF"),
                manifest=str(tmp / "manifest.jsonl"),
                profile_dir=str(tmp / "profile"),
                channel="chrome",
                headless=False,
                start_row=3,
                max_records=0,
                max_requests_per_minute=6,
                min_delay_seconds=4.0,
                max_delay_seconds=12.0,
                resume=True,
            )

            with patch("builtins.input", return_value=""), patch.object(
                GuardedRequestPlanner, "wait_before_request", lambda self: None
            ), patch.object(
                GuardedRequestPlanner, "maybe_long_pause", lambda self: None
            ):
                rc = run_patchright_download(args)

            self.assertEqual(rc, 0)
            page.goto.assert_called_once()
            self.assertIn("EP10000002", page.goto.call_args.args[0])
            self.assertTrue((tmp / "PDF" / "1-100" / "3_EP10000002.pdf").exists())
            self.assertFalse((tmp / "PDF" / "1-100" / "1_EP10000002.pdf").exists())

    def test_rechecks_doclist_when_decision_appears_after_initial_parse(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            csv_path = tmp / "data.csv"
            self._write_tasks_csv(csv_path)

            response = MagicMock()
            response.ok = True
            response.body.return_value = b"%PDF-1.4\nbody"
            response.headers = {"content-type": "application/pdf"}
            page = MagicMock()
            page.url = (
                "https://register.epo.org/application?number=EP10000000"
                "&lng=en&tab=doclist"
            )
            page.content.side_effect = [
                "<html><body>Loading document list</body></html>",
                "<html><body>Loading document list</body></html>",
                """
                <table>
                  <tr>
                    <td>01.01.2020</td>
                    <td><a href="/application?documentId=D1&number=EP10000000&lng=en&npl=false">
                      Decision to refuse the application (examining division)
                    </a></td>
                  </tr>
                </table>
                """,
            ]
            page.context.request.get.return_value = response
            self._install_fake_patchright(page)

            args = argparse.Namespace(
                input=str(csv_path),
                state=str(tmp / "state.sqlite"),
                out=str(tmp / "PDF"),
                manifest=str(tmp / "manifest.jsonl"),
                profile_dir=str(tmp / "profile"),
                channel="chrome",
                headless=False,
                max_records=1,
                max_requests_per_minute=6,
                min_delay_seconds=4.0,
                max_delay_seconds=12.0,
                resume=True,
            )

            with patch("builtins.input", return_value=""), patch.object(
                GuardedRequestPlanner, "wait_before_request", lambda self: None
            ), patch.object(
                GuardedRequestPlanner, "maybe_long_pause", lambda self: None
            ):
                rc = run_patchright_download(args)

            self.assertEqual(rc, 0)
            self.assertTrue((tmp / "PDF" / "1-100" / "1_EP10000000.pdf").exists())

    def test_not_found_error_records_seen_candidate_titles(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            csv_path = tmp / "data.csv"
            self._write_tasks_csv(csv_path)

            page = MagicMock()
            page.url = (
                "https://register.epo.org/application?number=EP10000000"
                "&lng=en&tab=doclist"
            )
            page.content.return_value = """
            <table>
              <tr>
                <td>01.01.2020</td>
                <td><a href="/application?documentId=D1&number=EP10000000&lng=en&npl=false">
                  Communication under Rule 71(3)
                </a></td>
              </tr>
            </table>
            """
            self._install_fake_patchright(page)

            args = argparse.Namespace(
                input=str(csv_path),
                state=str(tmp / "state.sqlite"),
                out=str(tmp / "PDF"),
                manifest=str(tmp / "manifest.jsonl"),
                profile_dir=str(tmp / "profile"),
                channel="chrome",
                headless=False,
                max_records=1,
                max_requests_per_minute=6,
                min_delay_seconds=4.0,
                max_delay_seconds=12.0,
                resume=True,
            )

            with patch("builtins.input", return_value=""), patch.object(
                GuardedRequestPlanner, "wait_before_request", lambda self: None
            ), patch.object(
                GuardedRequestPlanner, "maybe_long_pause", lambda self: None
            ):
                rc = run_patchright_download(args)

            with csv_path.open(encoding="utf-8-sig", newline="") as handle:
                row = next(csv.DictReader(handle))

            self.assertEqual(rc, 0)
            self.assertIn("candidates: 01.01.2020 | Communication under Rule 71(3)", row["报错原因"])

    def test_blocked_page_restarts_and_continues_next_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            csv_path = tmp / "data.csv"
            csv_path.write_text(
                "ep_appln_nr,ep_register_id,ep_appln_id,inpadoc_family_id,"
                "ep_decision,ep_decision_date,ep_filing_date\n"
                "10000000,EP10000000,10000000,10000000,reject,2020-01-01,2015-01-01\n"
                "10000001,EP10000001,10000001,10000001,reject,2020-01-01,2015-01-01\n",
                encoding="utf-8",
            )

            blocked_page = MagicMock()
            blocked_page.url = (
                "https://register.epo.org/application?number=EP10000000"
                "&lng=en&tab=doclist"
            )
            blocked_page.content.side_effect = [
                "<html cf-mitigated='challenge'>Checking...</html>",
                "<html cf-mitigated='challenge'>Checking...</html>",
            ]

            response = MagicMock()
            response.ok = True
            response.body.return_value = b"%PDF-1.4\nbody"
            normal_page = MagicMock()
            normal_page.url = (
                "https://register.epo.org/application?number=EP10000001"
                "&lng=en&tab=doclist"
            )
            normal_page.content.return_value = """
            <table>
              <tr>
                <td>01.01.2020</td>
                <td><a href="/application?documentId=D2&number=EP10000001&lng=en&npl=false">
                  Decision to refuse the application (examining division)
                </a></td>
              </tr>
            </table>
            """
            normal_page.context.request.get.return_value = response

            first_context = MagicMock()
            first_context.pages = [blocked_page]
            second_context = MagicMock()
            second_context.pages = [normal_page]
            playwright_obj = MagicMock()
            playwright_obj.chromium.launch_persistent_context.side_effect = [
                first_context,
                second_context,
            ]
            context_manager = MagicMock()
            context_manager.__enter__.return_value = playwright_obj
            context_manager.__exit__.return_value = False
            sync_api = types.ModuleType("patchright.sync_api")
            sync_api.sync_playwright = MagicMock(return_value=context_manager)
            patchright_mod = types.ModuleType("patchright")
            patchright_mod.sync_api = sync_api
            sys.modules["patchright"] = patchright_mod
            sys.modules["patchright.sync_api"] = sync_api
            self.addCleanup(sys.modules.pop, "patchright", None)
            self.addCleanup(sys.modules.pop, "patchright.sync_api", None)

            args = argparse.Namespace(
                input=str(csv_path),
                state=str(tmp / "state.sqlite"),
                out=str(tmp / "PDF"),
                manifest=str(tmp / "manifest.jsonl"),
                profile_dir=str(tmp / "profile"),
                channel="chrome",
                headless=False,
                max_records=0,
                max_requests_per_minute=6,
                min_delay_seconds=4.0,
                max_delay_seconds=12.0,
                task_timeout_seconds=120,
                enter_timeout_seconds=10,
                max_blocked_restarts=3,
                restart_cooldown_seconds=0,
                resume=True,
            )

            buf = io.StringIO()
            with patch("builtins.input", return_value=""), patch.object(
                GuardedRequestPlanner, "wait_before_request", lambda self: None
            ), patch.object(
                GuardedRequestPlanner, "maybe_long_pause", lambda self: None
            ), redirect_stdout(buf):
                rc = run_patchright_download(args)

            with sqlite3.connect(tmp / "state.sqlite") as conn:
                statuses = dict(
                    conn.execute("select ep_register_id, status from downloads").fetchall()
                )

            self.assertEqual(rc, 0)
            self.assertEqual(statuses["EP10000000"], "retry")
            self.assertEqual(statuses["EP10000001"], "downloaded")
            self.assertTrue((tmp / "PDF" / "1-100" / "2_EP10000001.pdf").exists())
            self.assertIn("blocked; restarting browser", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
