from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from stt_to_subtitle.backend_config import BackendSettings, MediaLibrary


@unittest.skipUnless(
    all(find_spec(name) for name in ("fastapi", "httpx", "requests")),
    "backend test dependencies are not installed",
)
class MediaStatusTests(unittest.TestCase):
    def setUp(self) -> None:
        from fastapi.testclient import TestClient
        from stt_to_subtitle.backend_api import create_backend_app
        from stt_to_subtitle.orchestrator import SubtitleOrchestrator

        root = Path(self.enterContext(TemporaryDirectory()))
        self.media = root / "media"
        self.media.mkdir()
        self.enterContext(patch.object(SubtitleOrchestrator, "start"))
        self.enterContext(patch.object(MediaLibrary, "_media_duration", return_value=5))
        settings = BackendSettings(
            state_dir=root / "state", media_root=self.media, stt_base_url="", stt_token="",
        )
        self.client = self.enterContext(TestClient(create_backend_app(settings)))
        self.store = self.client.app.state.orchestrator.store

    def job(
        self, job_id: str, operation: str, *, source: str = "sample.mp4",
        parent: str | None = None, status: str = "completed", **kwargs,
    ) -> None:
        (self.media / source).touch()
        options = kwargs.pop("options", {})
        if parent:
            options["pipeline_parent_job_id"] = parent
        self.store.create(
            job_id=job_id, operation=operation, source_rel=source,
            force_overwrite=False, status=status, options=options, **kwargs,
        )

    def generation(self, job_id: str, generation_id: str) -> None:
        self.store.create_subtitle_generation(
            job_id=job_id, generation_id=generation_id, translation_generation_id=None,
            transcript_hash="transcript", translation_hash="translation",
            renderer_version="1", render_hash="render", origin="rendered",
            srt_artifact_path="internal.srt", ass_artifact_path="internal.ass",
            srt_hash="srt", ass_hash="ass",
        )

    def publish(self, job_id: str, stem: str = "sample") -> None:
        self.generation(job_id, "published-" + job_id)
        srt = self.media / f"{stem}.ko.srt"
        ass = self.media / f"{stem}.ko.ass"
        srt.write_text("srt", encoding="utf-8")
        ass.write_text("ass", encoding="utf-8")
        self.store.publish_subtitle_generation(
            "published-" + job_id, srt_path=str(srt), ass_path=str(ass),
        )

    def item(self, **params) -> dict:
        response = self.client.get("/api/v1/media", params=params)
        self.assertEqual(response.status_code, 200)
        files = response.json()["files"]
        self.assertEqual(len(files), 1)
        return files[0]

    def test_read_only_refresh_distinguishes_one_and_both_missing(self) -> None:
        self.job("review", "review_translate")
        self.publish("review")
        self.assertEqual(self.item()["publication_status"], "published")
        for extension, missing in (("ass", ["ass"]), ("srt", ["srt", "ass"])):
            (self.media / f"sample.ko.{extension}").unlink()
            item = self.item(q="sample")
            self.assertEqual(item["publication_status"], "missing")
            self.assertEqual(item["missing_subtitle_formats"], missing)
            self.assertEqual(item["publication_job_id"], "review")
            self.assertIsNone(item["unpublished_job_id"])
        self.assertEqual(list(self.media.glob("*.ko.*")), [])
        self.assertEqual(len(self.store.list_jobs(limit=None)), 1)
        self.assertEqual(len(self.store.list_subtitle_generations("review")), 1)

    def test_draft_files_do_not_claim_untracked_or_external_subtitles(self) -> None:
        self.job("stt", "transcribe", status="transcription_completed")
        self.job("draft", "draft_translate", parent="stt")
        self.store.update("draft", srt_path="internal.srt", ass_path="internal.ass")
        item = self.item()
        self.assertTrue(item["has_completed_transcription"])
        self.assertEqual(item["unpublished_job_id"], "draft")
        self.assertEqual(item["publication_status"], "none")
        self.assertEqual(item["missing_subtitle_formats"], [])
        (self.media / "sample.ko.srt").touch()
        (self.media / "sample.ass").touch()
        item = self.item()
        self.assertTrue(item["has_untracked_subtitle"])
        self.assertTrue(item["has_external_subtitle"])
        self.assertFalse(item["has_system_subtitle"])
        self.assertEqual(item["localized_subtitle_formats"], ["srt"])
        self.assertEqual(item["missing_subtitle_formats"], [])

    def test_external_review_and_newer_edits_do_not_replace_publication(self) -> None:
        self.job("stt", "transcribe", status="transcription_completed")
        self.job("draft", "draft_translate", parent="stt")
        self.job("second", "review_translate", parent="draft")
        self.publish("second")
        self.generation("second", "edited")
        self.assertEqual(self.item()["unpublished_job_id"], "second")
        self.job("external", "external_review", parent="second", status="blocked")
        item = self.item()
        self.assertEqual(
            [(s["phase"], s["state"]) for s in item["translation_stages"]],
            [("draft_translation", "done"), ("review_translation", "done"),
             ("external_review", "blocked")],
        )
        self.store.update("external", status="completed")
        item = self.item()
        self.assertEqual(item["unpublished_job_id"], "external")
        self.assertEqual(item["publication_job_id"], "second")
        self.assertEqual(item["publication_status"], "published")

    def test_new_branch_excludes_old_reviews_tests_and_clip_jobs(self) -> None:
        self.job("stt", "transcribe", status="transcription_completed")
        self.job("draft", "draft_translate", parent="stt")
        self.job("second", "review_translate", parent="draft")
        self.job("retry", "draft_translate", parent="stt", status="translation_running")
        self.job("comparison", "transcribe", options={"comparison_id": "comparison"})
        self.job("test", "transcribe", is_test=True)
        self.job("clip", "transcribe", options={"transcript_review_audio": {}})
        item = self.item()
        self.assertEqual(item["latest_transcription_job_id"], "stt")
        self.assertEqual(item["translation_stages"], [
            {"job_id": "retry", "phase": "draft_translation", "state": "running"},
        ])
        self.job("new", "transcribe", status="audio_ready")
        self.job("older", "review_translate", parent="draft")
        item = self.item()
        self.assertEqual(item["latest_transcription_job_id"], "new")
        self.assertFalse(item["has_completed_transcription"])
        self.assertEqual(item["translation_stages"], [])

    def test_multipart_checks_each_physical_file(self) -> None:
        self.job("first", "review_translate", source="movie-pt1.mkv")
        self.publish("first", "movie-pt1")
        self.job("last", "review_translate", source="movie-pt2.mkv")
        self.publish("last", "movie-pt2")
        (self.media / "movie-pt2.ko.srt").unlink()
        (self.media / "movie-pt2.srt").touch()
        (self.media / "movie-pt3.mkv").touch()
        item = self.item()
        self.assertEqual(item["publication_status"], "missing")
        self.assertEqual(item["missing_subtitle_formats"], ["srt"])
        first, second, third = item["parts"]
        self.assertEqual(first["publication_status"], "published")
        self.assertEqual(second["publication_job_id"], "last")
        self.assertEqual(second["missing_subtitle_formats"], ["srt"])
        self.assertTrue(second["has_external_subtitle"])
        self.assertEqual(third["publication_status"], "none")
        self.assertTrue(third["can_start_transcription"])
        self.assertTrue(item["can_start_transcription"])

    def test_editing_transcript_preserves_previous_publication_separately(self) -> None:
        self.job("stt", "transcribe", status="transcription_completed")
        self.job(
            "draft", "draft_translate", parent="stt",
            options={"input_transcript_revision_id": "previous"},
        )
        self.job("second", "review_translate", parent="draft")
        self.publish("second")
        self.store.record_transcript_revision(
            revision_id="edited", job_id="stt", audio_revision_id=None,
            remote_job_id=None, backend="hybrid", model_revision="manual",
            options_hash="options", artifact_path="edited.json",
            content_hash="edited", origin="manual",
            status="transcription_completed", chunks_total=1,
        )
        item = self.item()
        self.assertTrue(item["has_completed_transcription"])
        self.assertEqual(item["translation_stages"], [])
        self.assertEqual(item["publication_job_id"], "second")
        self.assertEqual(item["publication_status"], "published")

    def test_legacy_output_path_identifies_published_job_after_file_loss(self) -> None:
        self.job("legacy", "full")
        self.store.update("legacy", srt_path=str(self.media / "sample.ko.srt"))
        item = self.item()
        self.assertTrue(item["has_completed_transcription"])
        self.assertEqual(item["publication_job_id"], "legacy")
        self.assertEqual(item["missing_subtitle_formats"], ["srt", "ass"])
        self.assertEqual(item["translation_stages"][0]["phase"], "review_translation")
