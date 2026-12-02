import hashlib
import inspect
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from io import BytesIO
from pathlib import Path

from worker import ACADEMIC_TRANSLATION_PROMPT, JobFailure, _validate_model_profile, academic_translation_prompt, inspect_output, build_cli_command, map_engine_percent, merge_page_outputs, parse_page_selection, child_environment, engine_progress, find_output, invalid_model_response_count, model_response_is_stalled, output_key, prepare_asset_links, process_job, resolve_pipeline, run_engine, verify_glossary_text, verify_source_bytes


class WorkerContractTests(unittest.TestCase):
    def test_auto_book_with_pdf_output_stays_on_the_pdf_pipeline(self):
        self.assertEqual(resolve_pipeline("dual", lambda: "book"), "paper")
        self.assertEqual(resolve_pipeline("both", lambda: "book"), "paper")
        self.assertEqual(resolve_pipeline("mono", lambda: "book"), "book")
        self.assertEqual(resolve_pipeline("dual", lambda: "paper"), "paper")

    def test_academic_prompt_requires_natural_chinese_and_preserves_source_fidelity(self):
        prompt = academic_translation_prompt("provider/academic-model")
        self.assertEqual(prompt, ACADEMIC_TRANSLATION_PROMPT)
        for required in (
            "idiomatic Chinese", "English word order", "numbers, units, citations",
            "LaTeX exactly", "terminology consistent", "Do not add, omit",
            "谁做什么", "明确谁跟随谁", "共同完成一项任务",
            "对图像进行分割→分割图像", "不得改变原文的条件", "参考文献不逐条翻译",
        ):
            self.assertIn(required, prompt)
        self.assertNotIn("Return only the translation", prompt)
        # The batch JSON contract belongs to the user message, not the system
        # prompt: the plain-text fallback would otherwise answer in JSON.
        self.assertNotIn("JSON array", prompt)
        self.assertFalse(prompt.startswith("/no_think"))
        self.assertEqual(
            academic_translation_prompt("Qwen3-Next-80B"),
            ACADEMIC_TRANSLATION_PROMPT,
        )

    def test_every_model_receives_the_academic_style_prompt(self):
        class CompletedProcess:
            returncode = 0

            def poll(self):
                return 0

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "source.pdf"
            source.write_bytes(b"%PDF-1.7\nsynthetic")
            output = root / "output"
            output.mkdir()
            with patch("subprocess.Popen", return_value=CompletedProcess()) as start, patch(
                "worker._grant_engine_access"
            ):
                run_engine(
                    {"mode": "dual", "model": "provider/academic-model"},
                    source, output, object(), "https://models.example.test/v1",
                    "synthetic-key", str(root / "cache"), 60,
                )
        command = start.call_args.args[0]
        self.assertEqual(
            command[command.index("--custom-system-prompt") + 1],
            ACADEMIC_TRANSLATION_PROMPT,
        )

    def test_model_profile_rejects_loopback_and_mismatched_models(self):
        job = {"model": "provider/model"}
        with self.assertRaisesRegex(JobFailure, "model_config_unavailable"):
            _validate_model_profile(
                {
                    "baseUrl": "https://127.0.0.1:11434/v1",
                    "model": "provider/model",
                    "apiKey": "synthetic-key",
                },
                job,
            )
        with self.assertRaisesRegex(JobFailure, "model_config_unavailable"):
            _validate_model_profile(
                {
                    "baseUrl": "https://models.example.test/v1",
                    "model": "other/model",
                    "apiKey": "synthetic-key",
                },
                job,
            )

    def test_cli_uses_local_engine_with_conservative_limits_and_no_secret_argument(self):
        args = build_cli_command(Path("/tmp/source.pdf"), Path("/tmp/out"), "dual")
        self.assertIn("--openaicompatible", args)
        self.assertIn("--no-mono", args)
        self.assertIn("--qps", args)
        self.assertIn("--no-auto-extract-glossary", args)
        self.assertIn("--openai-compatible-timeout", args)
        self.assertEqual(args[args.index("--openai-compatible-timeout") + 1], "60")
        self.assertIn("--openai-compatible-send-temperature", args)
        self.assertEqual(args[args.index("--openai-compatible-temperature") + 1], "0")
        self.assertEqual(args[args.index("--qps") + 1], "1")
        self.assertNotIn("--openai-compatible-api-key", args)
        self.assertNotIn("--openai-compatible-base-url", args)

    def test_white_background_compatibility_is_explicit(self):
        source = Path("/tmp/source.pdf")
        target = Path("/tmp/out")
        self.assertIn(
            "white_background_compat",
            inspect.signature(build_cli_command).parameters,
            "white-background PDF compatibility must be an explicit worker option",
        )
        normal = build_cli_command(source, target, "dual")
        white_background = build_cli_command(
            source, target, "dual", white_background_compat=True
        )
        self.assertNotIn("--ocr-workaround", normal)
        self.assertIn("--ocr-workaround", white_background)

    def test_selected_white_pages_preserve_other_pages(self):
        from pypdf import PdfReader, PdfWriter
        self.assertEqual(parse_page_selection("2,4-5", 5), [1, 3, 4])
        for invalid in ("0", "6", "3-2", "2,2", "1;rm"):
            with self.assertRaises(JobFailure):
                parse_page_selection(invalid, 5)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            original = root / "original.pdf"
            cleaned = root / "cleaned.pdf"
            merged = root / "merged.pdf"
            writer = PdfWriter()
            writer.add_blank_page(width=100, height=100)
            writer.add_blank_page(width=200, height=200)
            with original.open("wb") as target:
                writer.write(target)
            writer = PdfWriter()
            writer.add_blank_page(width=300, height=300)
            with cleaned.open("wb") as target:
                writer.write(target)
            merge_page_outputs(original, cleaned, merged, [1])
            pages = PdfReader(merged).pages
            self.assertEqual([int(page.mediabox.width) for page in pages], [100, 300])

    def test_raw_style_markup_new_in_translation_is_rejected(self):
        import fitz

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = fitz.open()
            page = source.new_page()
            page.insert_text((30, 50), "Source paper")
            original = source.tobytes()
            translated = fitz.open()
            page = translated.new_page()
            page.insert_text((30, 50), 'Chinese translation <style id="1">')
            output = root / "translated.pdf"
            translated.save(output)
            with self.assertRaisesRegex(JobFailure, "invalid_translation_markup"):
                inspect_output(output, hashlib.sha256(original).hexdigest(), 1, original)

            source_with_markup = fitz.open()
            page = source_with_markup.new_page()
            page.insert_text((30, 50), 'Code example <style id="1">')
            original_with_markup = source_with_markup.tobytes()
            inspect_output(
                output, hashlib.sha256(original_with_markup).hexdigest(), 1,
                original_with_markup,
            )

    def test_pdf_coverage_rejects_unchanged_body_but_allows_bilingual_original(self):
        import fitz

        paragraph = (
            "The robot follows the person through the workspace and adjusts its movement "
            "to avoid other people when they cross the path. The evaluation shows how "
            "this approach can improve collaboration under the same conditions."
        )
        with tempfile.TemporaryDirectory() as folder, fitz.open() as source, fitz.open() as translated:
            source.new_page().insert_textbox((30, 30, 420, 180), paragraph)
            original = source.tobytes()
            sha = hashlib.sha256(original).hexdigest()
            output = Path(folder) / "translated.pdf"
            page = translated.new_page()
            page.insert_textbox((30, 30, 340, 180), paragraph)
            page.insert_text((30, 220), "中文摘要。", fontname="china-ss")
            with self.assertRaisesRegex(JobFailure, "incomplete_translation"):
                output.write_bytes(translated.tobytes())
                inspect_output(output, sha, 1, original)

            page.add_redact_annot((25, 25, 420, 195))
            page.apply_redactions()
            page.insert_text((30, 50), "机器人跟随目标人物，并在行人经过时调整行进方向。", fontname="china-ss")
            with fitz.open() as dual:
                page = dual.new_page(width=1190, height=842)
                page.show_pdf_page(fitz.Rect(0, 0, 595, 842), source, 0)
                page.show_pdf_page(fitz.Rect(595, 0, 1190, 842), translated, 0)
                output.write_bytes(dual.tobytes())
            inspect_output(output, sha, 1, original, kind="dual")

    def test_partial_compatibility_cli_selects_only_requested_pages(self):
        args = build_cli_command(
            Path("/tmp/source.pdf"), Path("/tmp/out"), "dual",
            white_background_compat=True, pages="2,4-5",
        )
        self.assertEqual(args[args.index("--pages") + 1], "2,4-5")
        self.assertIn("--only-include-translated-page", args)
        self.assertIn("--ocr-workaround", args)

    def test_sealed_worker_environment_is_not_readable_by_same_uid_child(self):
        probe = (
            "import os,time; "
            "from worker import seal_process_credentials; "
            "os.environ['S3_SECRET_ACCESS_KEY']='synthetic-secret'; "
            "seal_process_credentials(); print(os.getpid(),flush=True); time.sleep(10)"
        )
        child = subprocess.Popen(
            [sys.executable, "-c", probe],
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert child.stdout is not None
            pid = int(child.stdout.readline().strip())
            with self.assertRaises(PermissionError):
                Path(f"/proc/{pid}/environ").read_bytes()
        finally:
            child.terminate()
            child.communicate(timeout=5)

    def test_glossary_hash_and_columns_are_verified_before_engine(self):
        csv = "source,target,tgt_lng\nBERT,双向编码器,zh-CN\n"
        digest = hashlib.sha256(csv.encode()).hexdigest()
        verify_glossary_text(csv, digest)
        args = build_cli_command(
            Path("/tmp/source.pdf"), Path("/tmp/out"), "dual", Path("/tmp/glossary.csv")
        )
        self.assertEqual(args[args.index("--glossaries") + 1], "/tmp/glossary.csv")
        with self.assertRaises(JobFailure):
            verify_glossary_text(csv, "0" * 64)
        with self.assertRaises(JobFailure):
            verify_glossary_text("source,target\nBERT,foo\n", digest)

    def test_cli_progress_is_bounded_before_output_validation(self):
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / "engine.log"
            self.assertEqual(engine_progress(log), 20)
            log.write_bytes(b"translate:  50%|#####| 5/10\r")
            self.assertEqual(engine_progress(log), 45)
            log.write_bytes(log.read_bytes() + b"save: 100%|##########| 10/10\r")
            self.assertEqual(engine_progress(log), 75)
            log.write_bytes(b"@@SCHOLAR_PROGRESS:33\n")
            self.assertEqual(engine_progress(log), 35)
            log.write_bytes(log.read_bytes() + b"@@SCHOLAR_PROGRESS:100\n")
            self.assertEqual(engine_progress(log), 75)

    def test_engine_percent_gives_parsing_a_small_share_of_the_badge(self):
        self.assertEqual(map_engine_percent(0), 0)
        self.assertEqual(map_engine_percent(10), 6)
        self.assertEqual(map_engine_percent(20), 12)
        self.assertAlmostEqual(map_engine_percent(57.5), 54.5)
        self.assertEqual(map_engine_percent(95), 97)
        self.assertEqual(map_engine_percent(100), 100)
        values = [map_engine_percent(p) for p in range(101)]
        self.assertEqual(values, sorted(values))

    def test_invalid_model_response_guard_requires_a_stall_and_repeated_errors(self):
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / "engine.log"
            log.write_bytes(
                b"Error Expecting value: line 1 column 1 (char 0) during translation. try fallback\n"
                b"Error Unterminated string starting at: line 4 column 15 (char 33) during translation. try fallback\n"
                b"Error Expecting value: line 1 column 1 (char 0) during translation. try fallback\n"
            )
            self.assertEqual(invalid_model_response_count(log), 3)
        self.assertFalse(
            model_response_is_stalled(
                elapsed_seconds=119, progress_advanced=False, invalid_responses_since_progress=3,
            )
        )
        self.assertFalse(
            model_response_is_stalled(
                elapsed_seconds=120, progress_advanced=True, invalid_responses_since_progress=3,
            )
        )
        self.assertFalse(
            model_response_is_stalled(
                elapsed_seconds=120, progress_advanced=False, invalid_responses_since_progress=2,
            )
        )
        self.assertTrue(
            model_response_is_stalled(
                elapsed_seconds=120, progress_advanced=False, invalid_responses_since_progress=3,
            )
        )

    def test_finds_only_one_translation_output_under_own_directory(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            derived = output / "source.zh-CN.dual.pdf"
            derived.write_bytes(b"%PDF-1.7\ntranslated")
            self.assertEqual(find_output(output, "dual"), derived)
            (output / "source-dual.pdf").write_bytes(b"%PDF-1.7\nother")
            with self.assertRaises(JobFailure):
                find_output(output, "dual")

    def test_account_cache_uses_only_read_only_shared_assets(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            assets = root / "assets" / ".cache" / "babeldoc"
            for name in ("fonts", "cmap", "models", "tiktoken"):
                (assets / name).mkdir(parents=True)
            account = root / "cache" / "account" / "request"
            prepare_asset_links(account, root / "assets")
            for name in ("fonts", "cmap", "models", "tiktoken"):
                self.assertEqual((account / ".cache" / "babeldoc" / name).resolve(), assets / name)
            prepare_asset_links(account, root / "assets")
            (account / ".cache" / "babeldoc" / "models").unlink()
            (account / ".cache" / "babeldoc" / "models").symlink_to(root)
            with self.assertRaises(JobFailure):
                prepare_asset_links(account, root / "assets")

    def test_database_error_terminates_translation_child(self):
        class FailingDb:
            def canceled(self, _job):
                raise RuntimeError("database unavailable")

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            output_dir = root / "output"
            output_dir.mkdir()
            with patch(
                "worker.build_cli_command",
                return_value=[sys.executable, "-c", "import time; time.sleep(30)"],
            ), patch("worker._terminate_process", wraps=__import__("worker")._terminate_process) as terminate:
                with self.assertRaisesRegex(RuntimeError, "database unavailable"):
                    run_engine(
                        {"mode": "dual", "model": "local-model"},
                        root / "source.pdf", output_dir, FailingDb(),
                        "http://model.internal:3168/v1", "synthetic-key",
                        str(root / "cache"), 60,
                    )
                self.assertEqual(terminate.call_count, 1)

    def test_derived_key_stays_beneath_account_and_job(self):
        account = "00000000-0000-4000-8000-000000000001"
        job = "00000000-0000-4000-8000-000000000002"
        self.assertEqual(
            output_key(account, job, "dual"),
            f"{account}/Scholar/translations/{job}/dual.pdf",
        )
        self.assertEqual(
            output_key(account, job, "epub"),
            f"{account}/Scholar/translations/{job}/book.epub",
        )
        with self.assertRaises(ValueError):
            output_key(account, job, "../source")

    def test_engine_child_receives_only_allowed_runtime_controls(self):
        allowed = {
            "OPENBLAS_NUM_THREADS": "1",
            "OMP_NUM_THREADS": "1",
            "MKL_NUM_THREADS": "1",
            "TOKENIZERS_PARALLELISM": "false",
        }
        with patch.dict(
            "worker.os.environ",
            {**allowed, "DATABASE_URL": "postgres://secret", "S3_SECRET_ACCESS_KEY": "secret"},
            clear=False,
        ):
            env = child_environment(
                "http://model.internal:3168/v1", "local-model", "synthetic-key", "/cache"
            )
        self.assertEqual(
            {name: env[name] for name in allowed},
            allowed,
        )
        self.assertEqual(env["PDF2ZH_OPENAI_COMPATIBLE_API_KEY"], "synthetic-key")
        self.assertNotIn("DATABASE_URL", env)
        self.assertNotIn("S3_SECRET_ACCESS_KEY", env)
        self.assertNotIn("POSTGRES_PASSWORD", env)

    def test_cancel_stops_the_isolated_engine_process(self):
        class FakeDb:
            def canceled(self, _job):
                return True

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            output_dir = root / "output"
            output_dir.mkdir()
            with patch(
                "worker.build_cli_command",
                return_value=[sys.executable, "-c", "import time; time.sleep(30)"],
            ):
                started = time.monotonic()
                with self.assertRaisesRegex(JobFailure, "canceled"):
                    run_engine(
                        {"mode": "dual", "model": "local-model"},
                        root / "source.pdf", output_dir, FakeDb(),
                        "http://model.internal:3168/v1", "synthetic-key",
                        str(root / "cache"), 60,
                    )
                self.assertLess(time.monotonic() - started, 8)

    def test_wrong_source_hash_never_runs_engine_or_uploads(self):
        account = "00000000-0000-4000-8000-000000000001"
        job = "00000000-0000-4000-8000-000000000002"
        content = b"%PDF-1.7\nprivate paper"

        class FakeDb:
            finished = None

            def source(self, _job):
                return {
                    "object_key": f"{account}/Scholar/versions/original.pdf",
                    "sha256": "a" * 64,
                    "file_size": len(content),
                }

            def canceled(self, _job):
                return False

            def finish(self, _job, state, error=None):
                self.finished = (state, error)
                return True

        class FakeS3:
            puts = 0

            def get_object(self, **_kwargs):
                return {"Body": BytesIO(content)}

            def put_object(self, **_kwargs):
                self.puts += 1

        db = FakeDb()
        s3 = FakeS3()
        result = process_job(
            {"id": job, "user_id": account, "source_sha256": "a" * 64,
             "source_size": len(content), "mode": "dual", "model": "local-model", "glossary_sha256": None},
            db, s3, bucket="books", base_url="http://model.internal:3168/v1",
            api_key="synthetic-key", cache_dir="/cache", timeout_seconds=60,
        )
        self.assertEqual(result, "source_integrity_failed")
        self.assertEqual(db.finished, ("failed", "source_integrity_failed"))
        self.assertEqual(s3.puts, 0)

    def test_failed_publication_removes_only_new_derived_object(self):
        import fitz

        account = "00000000-0000-4000-8000-000000000001"
        job_id = "00000000-0000-4000-8000-000000000002"
        with fitz.open() as source, fitz.open() as output:
            source.new_page()
            content = source.tobytes()
            output.new_page(width=1190)
            translated = output.tobytes()
        source_hash = hashlib.sha256(content).hexdigest()

        class FakeDb:
            finished = None

            def source(self, _job):
                return {"object_key": f"{account}/Scholar/versions/source.pdf"}

            def renew(self, _job, _progress):
                return True

            def canceled(self, _job):
                return False

            def publish(self, _job, _outputs, _version):
                return False

            def succeeded(self, _job):
                return False

            def finish(self, _job, state, error=None):
                self.finished = (state, error)
                return True

        class FakeS3:
            objects = {}
            deleted = []

            def get_object(self, *, Bucket, Key):
                if Key.endswith("/source.pdf"):
                    return {"Body": BytesIO(content)}
                return {"Body": BytesIO(self.objects[Key])}

            def put_object(self, *, Bucket, Key, Body, **_kwargs):
                self.objects[Key] = Body

            def delete_object(self, *, Bucket, Key):
                self.deleted.append(Key)
                self.objects.pop(Key, None)

        def fake_engine(_job, _source, output_dir, *_args):
            (output_dir / "source-dual.pdf").write_bytes(translated)

        db, s3 = FakeDb(), FakeS3()
        with tempfile.TemporaryDirectory() as cache, patch(
            "worker.prepare_asset_links"
        ), patch("worker.pdf_page_count", return_value=1), patch(
            "worker.count_raw_style_markers", return_value=0
        ), patch("worker.run_engine", side_effect=fake_engine):
            result = process_job(
                {"id": job_id, "user_id": account, "source_sha256": source_hash,
                 "source_size": len(content), "mode": "dual", "model": "local-model", "glossary_sha256": None},
                db, s3, bucket="books", base_url="http://model.internal:3168/v1",
                api_key="synthetic-key", cache_dir=cache, timeout_seconds=60,
            )
            self.assertEqual(list(Path(cache).iterdir()), [])
        self.assertEqual(result, "publish_rejected")
        self.assertEqual(db.finished, ("failed", "publish_rejected"))
        self.assertEqual(s3.deleted, [f"{account}/Scholar/translations/{job_id}/dual.pdf"])
        self.assertEqual(s3.objects, {})

    def test_lost_publish_reply_preserves_committed_output(self):
        import fitz

        account = "00000000-0000-4000-8000-000000000001"
        job_id = "00000000-0000-4000-8000-000000000002"
        with fitz.open() as source, fitz.open() as output:
            source.new_page()
            content = source.tobytes()
            output.new_page(width=1190)
            translated = output.tobytes()
        source_hash = hashlib.sha256(content).hexdigest()

        class FakeDb:
            def source(self, _job):
                return {"object_key": f"{account}/Scholar/versions/source.pdf"}

            def renew(self, _job, _progress):
                return True

            def canceled(self, _job):
                return False

            def publish(self, _job, _outputs, _version):
                raise ConnectionError("commit acknowledgement lost")

            def succeeded(self, _job):
                return True

            def finish(self, _job, _state, _error=None):
                raise AssertionError("committed job must not be failed")

        class FakeS3:
            def __init__(self):
                self.objects = {}
                self.deleted = []

            def get_object(self, *, Bucket, Key):
                if Key.endswith("/source.pdf"):
                    return {"Body": BytesIO(content)}
                return {"Body": BytesIO(self.objects[Key])}

            def put_object(self, *, Bucket, Key, Body, **_kwargs):
                self.objects[Key] = Body

            def delete_object(self, *, Bucket, Key):
                self.deleted.append(Key)

        def fake_engine(_job, _source, output_dir, *_args):
            (output_dir / "source-dual.pdf").write_bytes(translated)

        s3 = FakeS3()
        with tempfile.TemporaryDirectory() as cache, patch(
            "worker.prepare_asset_links"
        ), patch("worker.pdf_page_count", return_value=1), patch(
            "worker.count_raw_style_markers", return_value=0
        ), patch("worker.run_engine", side_effect=fake_engine):
            result = process_job(
                {"id": job_id, "user_id": account, "source_sha256": source_hash,
                 "source_size": len(content), "mode": "dual", "model": "local-model", "glossary_sha256": None},
                FakeDb(), s3, bucket="books", base_url="http://model.internal:3168/v1",
                api_key="synthetic-key", cache_dir=cache, timeout_seconds=60,
            )
        self.assertEqual(result, "succeeded")
        self.assertEqual(s3.deleted, [])
        self.assertIn(f"{account}/Scholar/translations/{job_id}/dual.pdf", s3.objects)

    def test_source_hash_is_checked_before_translation(self):
        content = b"%PDF-1.7\nprivate paper"
        digest = hashlib.sha256(content).hexdigest()
        verify_source_bytes(content, digest, len(content))
        with self.assertRaises(ValueError):
            verify_source_bytes(content, "0" * 64, len(content))


    def test_root_hands_off_the_full_workspace_once(self):
        class CompletedProcess:
            returncode = 0

            def poll(self):
                return 0

        class IdleDb:
            def canceled(self, _job):
                return False

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "source.pdf"
            source.write_bytes(b"%PDF-1.4\nsource")
            output = root / "output"
            output.mkdir()
            with patch("os.geteuid", return_value=0), patch(
                "worker._grant_engine_access"
            ) as handoff, patch("subprocess.Popen", return_value=CompletedProcess()):
                run_engine(
                    {"mode": "dual", "model": "local-model"},
                    source, output, IdleDb(), "http://model.internal:3168/v1",
                    "synthetic-key", str(root / "cache"), 60,
                )
            handoff.assert_called_once_with(root)

        handoff_source = inspect.getsource(__import__("worker")._grant_engine_access)
        self.assertIn("topdown=False", handoff_source)
        self.assertIn("os.chown(current, 1000, 0)", handoff_source)
        self.assertIn("os.chmod(current, 0o770)", handoff_source)


class WorkspaceCleanupTests(unittest.TestCase):
    def test_workdir_removes_directories_the_engine_locked_down(self):
        with tempfile.TemporaryDirectory() as cache:
            holder = {}
            with __import__("worker")._WorkDir(cache) as folder:
                holder["path"] = folder
                nested = Path(folder) / "cache" / "Microsoft"
                nested.mkdir(parents=True)
                (nested / "state.db").write_bytes(b"synthetic")
                os.chmod(nested, 0o700)
            self.assertFalse(Path(holder["path"]).exists())

    def test_cleanup_never_raises_when_permissions_cannot_be_reset(self):
        created = tempfile.mkdtemp()
        try:
            with patch("worker.os.chown", side_effect=PermissionError), patch("shutil.rmtree"):
                __import__("worker")._remove_workdir(created)
            self.assertTrue(Path(created).exists())
        finally:
            import shutil

            shutil.rmtree(created, ignore_errors=True)

    def test_signal_failure_does_not_mask_the_job_failure(self):
        class Process:
            pid = 424242

            def poll(self):
                return None

            def wait(self, timeout=None):
                return 0

        with patch("os.killpg", side_effect=PermissionError):
            __import__("worker")._terminate_process(Process())


if __name__ == "__main__":
    unittest.main()
