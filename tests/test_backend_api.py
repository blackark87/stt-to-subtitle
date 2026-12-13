from importlib.util import find_spec
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from stt_to_subtitle.backend_config import BackendSettings


BACKEND_TESTS_AVAILABLE = all(
    find_spec(module) is not None
    for module in ("fastapi", "httpx", "requests")
)


@unittest.skipUnless(
    BACKEND_TESTS_AVAILABLE,
    "backend test dependencies are not installed",
)
class BackendAPIBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        # Route fixtures must not start workers that consume jobs or outlive the DB.
        self.enterContext(patch("stt_to_subtitle.orchestrator.SubtitleOrchestrator.start"))
        self.enterContext(patch(
            "stt_to_subtitle.service_clients.STTAPIClient.check_readiness",
            return_value={"status": "ready", "backends": {"hybrid": {"status": "ready"}}},
        ))

    def test_venice_key_probe_selection_and_clear_never_return_the_key(self) -> None:
        from fastapi.testclient import TestClient
        from stt_to_subtitle.backend_api import create_backend_app

        with TemporaryDirectory() as directory:
            root = Path(directory)
            settings = BackendSettings(state_dir=root / "state", media_root=root, stt_base_url="", stt_token="")
            with (
                patch("stt_to_subtitle.orchestrator.list_external_models", return_value=["model-a"]) as check,
                TestClient(create_backend_app(settings)) as client,
            ):
                base = "/api/v1/settings/external-models"
                target = base + "/venice"
                self.assertEqual(client.put(base + "/retired", json={}).status_code, 422)
                stored = client.put(target, json={"credential": " test-venice-key ", "base_url": "https://ignored.test"})
                self.assertEqual(stored.json()["base_url"], "https://api.venice.ai/api/v1")
                self.assertFalse(stored.json()["configured"])
                check.assert_not_called()
                checked = client.post(target + "/probe")
                self.assertEqual(checked.json()["models"], ["model-a"])
                self.assertEqual(check.call_args.kwargs["credential"], "test-venice-key")
                selected = client.put(target + "/model", json={"model": "model-a"})
                self.assertTrue(selected.json()["configured"])
                listed = client.get(base)
                self.assertEqual([item["provider"] for item in listed.json()["items"]], ["openrouter", "venice"])
                cleared = client.put(target, json={"clear_credential": True})
                self.assertFalse(cleared.json()["credential_configured"])
                check.assert_called_once()
                for response in (stored, checked, selected, listed, cleared):
                    self.assertNotIn("test-venice-key", response.text)

    def test_openrouter_routing_persists_and_rejects_stale_or_ineligible_pins(self) -> None:
        from fastapi.testclient import TestClient
        from stt_to_subtitle.backend_api import create_backend_app

        with TemporaryDirectory() as directory:
            root = Path(directory)
            settings = BackendSettings(state_dir=root / "state", media_root=root, stt_base_url="", stt_token="")
            target = "/api/v1/settings/external-models/openrouter"
            model = "org/model"
            selection = {"model": model, "upstream_provider": "host/fp8", "zdr": True}
            with (
                patch("stt_to_subtitle.orchestrator.list_external_models", return_value=[model, "org/b"]),
                patch("stt_to_subtitle.orchestrator.list_openrouter_providers", return_value=[
                    {"tag": "host/fp8", "name": "Host", "zdr": True, "safety_retention": False},
                    {"tag": "unsupported", "name": "No", "zdr": False, "safety_retention": False},
                    {"tag": "safety", "name": "Safety", "zdr": True, "safety_retention": True},
                ]) as providers,
                TestClient(create_backend_app(settings)) as client,
            ):
                client.put(target, json={"credential": "secret-api-key"}).raise_for_status()
                client.post(target + "/probe").raise_for_status()
                client.put(target + "/model", json={"model": model}).raise_for_status()
                self.assertEqual(client.get(target + "/providers", params={"model": "unknown"}).status_code, 400)
                providers.assert_not_called()
                listed = client.get(target + "/providers", params={"model": model})
                self.assertEqual(len(listed.json()["items"]), 3)
                self.assertNotIn("secret-api-key", listed.text)
                for tag in ("unsupported", "missing", "safety"):
                    rejected = client.put(target + "/routing", json={**selection, "upstream_provider": tag})
                    self.assertEqual(rejected.status_code, 400)
                saved = client.put(target + "/routing", json=selection)
                self.assertEqual(saved.status_code, 200)
                self.assertNotIn("secret-api-key", saved.text)
                self.assertTrue(saved.json()["zdr"])
                self.assertEqual(saved.json()["upstream_provider"], "host/fp8")
                self.assertEqual(client.put(target + "/routing", json={"zdr": False}).status_code, 422)
                self.assertEqual(client.post(target + "/probe").json()["upstream_provider"], "host/fp8")
            with TestClient(create_backend_app(settings)) as client:
                profile = client.get("/api/v1/settings/external-models").json()["items"][0]
                self.assertTrue(profile["zdr"])
                self.assertEqual(profile["upstream_provider"], "host/fp8")
                changed = client.put(target + "/model", json={"model": "org/b"}).json()
                self.assertIsNone(changed["upstream_provider"])
                self.assertTrue(changed["zdr"])
                stale = client.put(target + "/routing", json={**selection, "upstream_provider": None})
                self.assertEqual(stale.status_code, 400)

    def test_restart_passes_openrouter_provider_pin(self) -> None:
        from fastapi.testclient import TestClient
        from stt_to_subtitle.backend_api import create_backend_app
        with TemporaryDirectory() as directory:
            root = Path(directory)
            settings = BackendSettings(state_dir=root / "state", media_root=root, stt_base_url="", stt_token="")
            with TestClient(create_backend_app(settings)) as client:
                service = client.app.state.orchestrator
                service.stop()
                job = service.store.create(
                    job_id="restart", source_rel="test.mkv", force_overwrite=False, options={},
                    operation="external_review",
                )
                with patch.object(service, "restart_translation", return_value=job) as restart:
                    response = client.post("/api/v1/jobs/restart/restart-translation", json={"model": "deepseek/deepseek-v4.1-flash", "upstream_provider": "wafer/mxfp4"})
                self.assertEqual(response.status_code, 200)
                restart.assert_called_once_with("restart", prompt_category_id=None, transcript_revision_id=None, model="deepseek/deepseek-v4.1-flash", upstream_provider="wafer/mxfp4")
                invalid = client.post("/api/v1/jobs/restart/restart-translation", json={"upstream_provider": "invalid provider"})
                self.assertEqual(invalid.status_code, 422)

    def test_translation_routes_use_optional_models_without_requesting_external_review(self) -> None:
        from fastapi.testclient import TestClient

        from stt_to_subtitle.backend_api import create_backend_app

        with TemporaryDirectory() as directory:
            root = Path(directory)
            media_root = root / "media"
            media_root.mkdir()
            settings = BackendSettings(
                state_dir=root / "state", media_root=media_root,
                stt_base_url="", stt_token="",
            )
            with TestClient(create_backend_app(settings)) as client:
                client.app.state.orchestrator.stop()
                with patch(
                    "stt_to_subtitle.backend_jobs_api.service_from_request"
                ) as service:
                    create = service.return_value.create_phase_translation_jobs
                    create.return_value = []
                    for path, stage, mode in (
                        ("draft-translate", "draft", "draft_only"),
                        ("review-translate", "review", "review_existing"),
                        ("translate", "draft", "draft_only"),
                        ("translate", "review", "review_existing"),
                    ):
                        with self.subTest(path=path):
                            url = f"/api/v1/jobs/actions/{path}"
                            payload = {
                                "job_ids": ["draft-job"], "prompt_category_id": "jav",
                                "translation_mode": mode,
                            }
                            for selection in (
                                {},
                                {"provider": "venice", "model": "model-a"},
                                {"provider": "openrouter", "model": "model-b", "upstream_provider": "wafer"},
                            ):
                                create.reset_mock()
                                response = client.post(url, json={**payload, **selection})
                                self.assertEqual(response.status_code, 201)
                                create.assert_called_once_with(
                                    ["draft-job"], prompt_category_id="jav", stage=stage,
                                    provider=selection.get("provider"), model=selection.get("model"),
                                    upstream_provider=selection.get("upstream_provider"),
                                )
                            service.return_value.create_external_review_jobs.assert_not_called()
                            invalid = client.post(url, json={**payload, "replace_subtitles": True})
                            self.assertEqual(invalid.status_code, 422)

    def test_external_review_passes_subtitle_replacement_choice(self) -> None:
        from fastapi.testclient import TestClient

        from stt_to_subtitle.backend_api import create_backend_app

        with TemporaryDirectory() as directory:
            root = Path(directory)
            media_root = root / "media"
            media_root.mkdir()
            settings = BackendSettings(
                state_dir=root / "state",
                media_root=media_root,
                stt_base_url="",
                stt_token="",
            )
            with TestClient(create_backend_app(settings)) as client:
                client.app.state.orchestrator.stop()
                with patch(
                    "stt_to_subtitle.backend_jobs_api.service_from_request"
                ) as service_from_request:
                    create = (
                        service_from_request.return_value
                        .create_external_review_jobs
                    )
                    create.return_value = []
                    request = {
                        "job_ids": ["review-job"],
                        "provider": "venice",
                        "model": "model",
                    }
                    invalid = client.post(
                        "/api/v1/jobs/actions/external-review",
                        json={**request, "prompt_category_id": "jav"},
                    )
                    self.assertEqual(invalid.status_code, 422)
                    create.assert_not_called()
                    selected = client.post(
                        "/api/v1/jobs/actions/external-review",
                        json={**request, "replace_subtitles": True},
                    )
                    self.assertEqual(selected.status_code, 201)
                    create.assert_called_with(
                        ["review-job"],
                        provider="venice",
                        model="model",
                        replace_subtitles=True,
                    )
                    preserved = client.post(
                        "/api/v1/jobs/actions/external-review", json=request
                    )
                    self.assertEqual(preserved.status_code, 201)
                    create.assert_called_with(
                        ["review-job"],
                        provider="venice",
                        model="model",
                        replace_subtitles=False,
                    )

    def test_ollama_models_can_be_listed_and_unloaded(self) -> None:
        from fastapi.testclient import TestClient

        from stt_to_subtitle.backend_api import create_backend_app

        with TemporaryDirectory() as directory:
            root = Path(directory)
            media_root = root / "media"
            media_root.mkdir()
            settings = BackendSettings(
                state_dir=root / "state",
                media_root=media_root,
                stt_base_url="http://runtime:8100",
                stt_token="",
                ollama_vram_guard_base_url="http://ollama.test:11434",
                ollama_vram_guard_target_model="gemma:test",
            )
            with patch(
                "stt_to_subtitle.backend_settings_api.OllamaClient"
            ) as client_class:
                ollama = client_class.return_value
                ollama.loaded_models.side_effect = [
                    {"gemma:test"},
                    {"gemma:test"},
                    set(),
                    set(),
                ]
                with TestClient(create_backend_app(settings)) as client:
                    client.app.state.orchestrator.stop()
                    self.assertEqual(
                        client.get("/api/v1/operations/ollama/models").json(),
                        {"models": ["gemma:test"]},
                    )
                    response = client.post(
                        "/api/v1/operations/ollama/models/unload",
                        json={"model": "gemma:test"},
                    )
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(
                        response.json(),
                        {"models": [], "unloaded": True},
                    )
                    ollama.unload.assert_called_once_with("gemma:test")
                    missing = client.post(
                        "/api/v1/operations/ollama/models/unload",
                        json={"model": "unknown"},
                    )
                    self.assertEqual(missing.status_code, 404)
                    ollama.unload.assert_called_once()

    def test_exposes_complete_versioned_api_without_html_routes(self) -> None:
        from stt_to_subtitle.backend_api import create_backend_app

        with TemporaryDirectory() as directory:
            root = Path(directory)
            media_root = root / "media"
            media_root.mkdir()
            app = create_backend_app(
                BackendSettings(
                    state_dir=root / "state",
                    media_root=media_root,
                    stt_base_url="http://runtime:8100",
                    stt_token="",
                )
            )

        paths = {str(getattr(route, "path", "")) for route in app.routes}
        self.assertIn("/healthz", paths)
        self.assertIn("/readyz", paths)
        self.assertNotIn("/api/jobs", paths)
        self.assertIn("/api/v1/jobs", paths)
        self.assertIn("/api/v1/jobs/actions/retry", paths)
        self.assertIn("/api/v1/jobs/actions/translate", paths)
        self.assertIn("/api/v1/jobs/{job_id}/retry", paths)
        self.assertIn("/api/v1/jobs/{job_id}/reprocess", paths)
        self.assertIn("/api/v1/jobs/{job_id}/artifacts/{kind}", paths)
        self.assertIn("/api/v1/media", paths)
        self.assertIn("/api/v1/media/file", paths)
        self.assertIn("/api/v1/dashboard/library-progress", paths)
        self.assertIn("/api/v1/settings", paths)
        self.assertIn("/api/v1/settings/servers", paths)
        self.assertIn("/api/v1/transcribers", paths)
        self.assertIn("/api/v1/transcribers/{transcriber_id}", paths)
        self.assertIn("/api/v1/transcribers/{transcriber_id}/probe", paths)
        self.assertIn(
            "/api/v1/translation-groups/{stage}/servers/{endpoint_id}/model",
            paths,
        )
        self.assertIn("/api/v1/translation-groups/{stage}/servers", paths)
        self.assertIn(
            "/api/v1/translation-groups/{stage}/servers/{endpoint_id}/routing",
            paths,
        )
        self.assertIn("/api/v1/settings/subtitle-validator", paths)
        self.assertIn("/api/v1/settings/external-models", paths)
        self.assertNotIn("/api/v1/settings/external-models/{provider}/login", paths)
        self.assertNotIn("/api/v1/settings/external-models/{provider}/login/{login_id}", paths)
        self.assertIn(
            "/api/v1/settings/external-models/{provider}/probe",
            paths,
        )
        self.assertIn("/api/v1/jobs/actions/draft-translate", paths)
        self.assertIn("/api/v1/jobs/actions/review-translate", paths)
        self.assertIn("/api/v1/jobs/actions/external-review", paths)
        self.assertIn(
            "/api/v1/jobs/{job_id}/translation-generations/"
            "{generation_id}/items/{segment_id}",
            paths,
        )
        self.assertIn(
            "/api/v1/jobs/{job_id}/translation-generations/"
            "{generation_id}/timeline",
            paths,
        )
        self.assertIn("/api/v1/settings/path-display-rules", paths)
        self.assertIn("/api/v1/settings/prompt-categories", paths)
        self.assertIn("/api/v1/settings/translation-feedback", paths)
        self.assertIn("/api/v1/settings/prompt-improvements", paths)
        self.assertIn("/api/v1/settings/prompt-drafts", paths)
        self.assertNotIn("/api/v1/comparisons", paths)
        self.assertIn("/api/v1/operations/metrics", paths)
        self.assertIn("/api/v1/operations/ollama/models", paths)
        self.assertIn("/api/v1/operations/ollama/models/unload", paths)
        self.assertIn(
            "/api/v1/operations/metrics/media-durations",
            paths,
        )
        self.assertGreaterEqual(
            len([path for path in paths if path.startswith("/api/v1/")]),
            35,
        )
        self.assertNotIn("/jobs/events", paths)
        self.assertNotIn("/", paths)
        self.assertNotIn("/jobs", paths)
        self.assertNotIn("/settings", paths)
        self.assertNotIn("/static", paths)

        selection_schema = app.openapi()["components"]["schemas"][
            "TranslationSelectionRequest"
        ]
        translation_mode = selection_schema["properties"]["translation_mode"]
        self.assertEqual(translation_mode["default"], "draft_only")
        self.assertEqual(
            translation_mode["enum"],
            ["draft_only", "review_existing", "draft_and_review"],
        )
        self.assertIn("target_stage", selection_schema["properties"])

    def test_compact_editor_payloads_omit_heavy_artifact_metadata(self) -> None:
        from fastapi.testclient import TestClient

        from stt_to_subtitle.backend_api import create_backend_app

        with TemporaryDirectory() as directory:
            root = Path(directory)
            media_root = root / "media"
            media_root.mkdir()
            (media_root / "sample.mp4").write_bytes(b"media")
            transcript_path = root / "transcript.json"
            transcript_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "job_id": "compact-job",
                        "words": [{"id": "word-1", "text": "heavy"}],
                        "segments": [
                            {
                                "id": "segment-1",
                                "start": 1.25,
                                "end": 2.5,
                                "speaker": "SPEAKER_00",
                                "text": "こんにちは",
                                "word_ids": ["word-1"],
                                "decision": {"trace": "unused"},
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            settings = BackendSettings(
                state_dir=root / "state",
                media_root=media_root,
                stt_base_url="http://runtime:8100",
                stt_token="",
            )
            with TestClient(create_backend_app(settings)) as client:
                service = client.app.state.orchestrator
                service.stop()
                job = service.store.create(
                    job_id="compact-job",
                    source_rel="sample.mp4",
                    force_overwrite=False,
                    options={},
                    operation="translate",
                )
                service.store.update(
                    job.id,
                    transcript_path=str(transcript_path),
                    status="translation_running",
                )
                service.store.create_translation_generation(
                    generation_id="generation-1",
                    job_id=job.id,
                    transcript_job_id=job.id,
                    transcript_hash="transcript-hash",
                    prompt_hash="prompt-hash",
                    endpoint_key="builtin",
                    model="model-1",
                    config_hash="config-hash",
                    artifact_path=str(root / "translation.json"),
                    origin="automatic",
                )
                service.store.save_translation_batch(
                    "generation-1",
                    batch_index=0,
                    generation_attempt=0,
                    kind="remote",
                    items=[
                        {
                            "id": "segment-1",
                            "text": "안녕하세요",
                            "source_hash": "source-hash",
                            "segment_index": 0,
                        }
                    ],
                )

                full_transcript = client.get(
                    f"/api/v1/jobs/{job.id}/artifacts/transcript"
                )
                compact_transcript = client.get(
                    f"/api/v1/jobs/{job.id}/artifacts/transcript",
                    params={"compact": True},
                )
                compact_items = client.get(
                    f"/api/v1/jobs/{job.id}/translation-generations/"
                    "generation-1/items",
                    params={"compact": True},
                )

        self.assertEqual(full_transcript.status_code, 200)
        self.assertIn("words", full_transcript.json())
        self.assertEqual(compact_transcript.status_code, 200)
        self.assertEqual(
            compact_transcript.json(),
            {
                "schema_version": 1,
                "job_id": "compact-job",
                "segments": [
                    {
                        "id": "segment-1",
                        "start": 1.25,
                        "end": 2.5,
                        "speaker": "SPEAKER_00",
                        "text": "こんにちは",
                    }
                ],
            },
        )
        self.assertEqual(compact_items.status_code, 200)
        payload = compact_items.json()
        self.assertEqual(payload["generation"]["model"], "model-1")
        self.assertEqual(
            payload["items"],
            [{"id": "segment-1", "text": "안녕하세요"}],
        )
        self.assertEqual(payload["batches"], [])

    def test_public_api_rejects_combined_pipeline_requests(self) -> None:
        from fastapi.testclient import TestClient

        from stt_to_subtitle.backend_api import create_backend_app

        with TemporaryDirectory() as directory:
            root = Path(directory)
            media_root = root / "media"
            media_root.mkdir()
            settings = BackendSettings(
                state_dir=root / "state",
                media_root=media_root,
                stt_base_url="http://runtime:8100",
                stt_token="",
            )
            with TestClient(create_backend_app(settings)) as client:
                client.app.state.orchestrator.stop()

                create_response = client.post(
                    "/api/v1/jobs",
                    json={"operation": "full"},
                )
                combined_response = client.post(
                    "/api/v1/jobs/actions/translate",
                    json={
                        "job_ids": ["previous-phase"],
                        "prompt_category_id": "jav",
                        "translation_mode": "draft_and_review",
                    },
                )
                reprocess_response = client.post(
                    "/api/v1/jobs/previous-phase/reprocess",
                    json={"operation": "full"},
                )

            self.assertEqual(create_response.status_code, 409)
            self.assertEqual(combined_response.status_code, 409)
            self.assertEqual(reprocess_response.status_code, 422)

    def test_public_api_accepts_recall_union_hybrid_test_job(self) -> None:
        from fastapi.testclient import TestClient

        from stt_to_subtitle.backend_api import create_backend_app

        with TemporaryDirectory() as directory:
            root = Path(directory)
            media_root = root / "media"
            media_root.mkdir()
            (media_root / "sample.mp4").write_bytes(b"media")
            settings = BackendSettings(
                state_dir=root / "state",
                media_root=media_root,
                stt_base_url="http://runtime:8100",
                stt_token="",
            )
            with TestClient(create_backend_app(settings)) as client:
                client.app.state.orchestrator.stop()
                response = client.post(
                    "/api/v1/jobs",
                    json={
                        "source_rels": ["sample.mp4"],
                        "operation": "transcribe",
                        "is_test": True,
                        "options": {
                            "backend": "hybrid",
                            "owsm_audit": {
                                "minimum_extra_characters": 20,
                            },
                        },
                    },
                )

        self.assertEqual(response.status_code, 201)
        item = response.json()["items"][0]
        self.assertTrue(item["is_test"])
        self.assertEqual(item["options"]["backend"], "hybrid")
        self.assertEqual(
            item["options"]["owsm_audit"]["minimum_extra_characters"],
            20,
        )

    def test_health_and_job_list_run_without_html_application(self) -> None:
        from fastapi.testclient import TestClient

        from stt_to_subtitle.backend_api import create_backend_app

        with TemporaryDirectory() as directory:
            root = Path(directory)
            media_root = root / "media"
            media_root.mkdir()
            settings = BackendSettings(
                state_dir=root / "state",
                media_root=media_root,
                stt_base_url="http://runtime:8100",
                stt_token="",
            )
            with TestClient(create_backend_app(settings)) as client:
                health = client.get("/healthz")
                readiness = client.get("/readyz")
                jobs = client.get("/api/v1/jobs")
                dashboard = client.get("/api/v1/dashboard")
                settings_response = client.get("/api/v1/settings")
                capabilities = client.get("/api/v1/capabilities")
                openrouter = client.put(
                    "/api/v1/settings/external-models/openrouter",
                    json={"credential": "legacy-key"},
                )

        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.json()["status"], "ok")
        self.assertEqual(readiness.status_code, 200)
        self.assertEqual(jobs.status_code, 200)
        self.assertEqual(jobs.json()["items"], [])
        self.assertEqual(jobs.json()["total"], 0)
        self.assertEqual(dashboard.status_code, 200)
        self.assertEqual(dashboard.json()["active_jobs"], [])
        self.assertEqual(dashboard.json()["attention_jobs"], [])
        self.assertEqual(dashboard.json()["recent_completed"], [])
        self.assertEqual(
            dashboard.json()["completion_counts"],
            {"audio": 0, "transcription": 0, "subtitle": 0},
        )
        self.assertEqual(
            dashboard.json()["state_samples"],
            {
                "waiting": [],
                "paused": [],
                "blocked": [],
                "stopped": [],
                "failed": [],
            },
        )
        self.assertEqual(settings_response.status_code, 200)
        self.assertEqual(capabilities.status_code, 200)
        self.assertEqual(
            capabilities.json()["external_model_providers"],
            ["openrouter", "venice"],
        )
        self.assertEqual(openrouter.status_code, 200)
        self.assertTrue(openrouter.json()["credential_configured"])
        self.assertNotIn("legacy-key", openrouter.text)
        self.assertNotIn(
            "stt_token",
            settings_response.json()["servers"],
        )

    def test_job_list_includes_optional_nfo_title_and_poster(self) -> None:
        from fastapi.testclient import TestClient

        from stt_to_subtitle.backend_api import create_backend_app

        with TemporaryDirectory() as directory:
            root = Path(directory)
            media_root = root / "media"
            media_root.mkdir()
            (media_root / "with-metadata.mkv").write_bytes(b"media")
            (media_root / "with-metadata.nfo").write_text(
                "<movie><title>작업 목록 제목</title></movie>",
                encoding="utf-8",
            )
            (media_root / "with-metadata-poster.jpg").write_bytes(b"poster")
            settings = BackendSettings(
                state_dir=root / "state",
                media_root=media_root,
                stt_base_url="http://runtime:8100",
                stt_token="",
            )
            with TestClient(create_backend_app(settings)) as client:
                service = client.app.state.orchestrator
                service.store.create(
                    job_id="with-metadata",
                    source_rel="with-metadata.mkv",
                    force_overwrite=False,
                    is_test=True,
                    options={},
                )
                service.store.create(
                    job_id="missing-media",
                    source_rel="missing-media.mkv",
                    force_overwrite=False,
                    options={},
                )
                response = client.get("/api/v1/jobs")

        self.assertEqual(response.status_code, 200)
        jobs = {item["id"]: item for item in response.json()["items"]}
        self.assertEqual(jobs["with-metadata"]["nfo_title"], "작업 목록 제목")
        self.assertTrue(jobs["with-metadata"]["is_test"])
        self.assertFalse(jobs["missing-media"]["is_test"])
        self.assertEqual(
            jobs["with-metadata"]["poster_path"],
            "with-metadata-poster.jpg",
        )
        self.assertIsNone(jobs["missing-media"]["nfo_title"])
        self.assertIsNone(jobs["missing-media"]["poster_path"])

    def test_job_detail_groups_independent_phase_runs_as_one_workflow(self) -> None:
        from fastapi.testclient import TestClient

        from stt_to_subtitle.backend_api import create_backend_app

        with TemporaryDirectory() as directory:
            root = Path(directory)
            media_root = root / "media"
            media_root.mkdir()
            (media_root / "sample.mp4").write_bytes(b"media")
            settings = BackendSettings(
                state_dir=root / "state",
                media_root=media_root,
                stt_base_url="http://runtime:8100",
                stt_token="",
            )
            with TestClient(create_backend_app(settings)) as client:
                service = client.app.state.orchestrator
                service.stop()
                service.store.create(
                    job_id="transcription-root",
                    source_rel="sample.mp4",
                    force_overwrite=False,
                    options={},
                    operation="transcribe",
                )
                service.store.create(
                    job_id="draft-phase",
                    source_rel="sample.mp4",
                    force_overwrite=False,
                    options={"pipeline_parent_job_id": "transcription-root"},
                    operation="draft_translate",
                )
                service.store.create(
                    job_id="review-phase",
                    source_rel="sample.mp4",
                    force_overwrite=False,
                    options={"pipeline_parent_job_id": "draft-phase"},
                    operation="review_translate",
                )
                service.store.create(
                    job_id="unrelated-run",
                    source_rel="sample.mp4",
                    force_overwrite=False,
                    options={},
                    operation="transcribe",
                )
                response = client.get("/api/v1/jobs/review-phase")

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["workflow_root_job_id"], "transcription-root")
        self.assertEqual(
            [item["id"] for item in payload["workflow_jobs"]],
            ["transcription-root", "draft-phase", "review-phase"],
        )
        self.assertEqual(payload["parent_job"]["id"], "draft-phase")
        self.assertEqual(payload["child_jobs"], [])
        self.assertEqual(payload["workflow_history_jobs"], [])

    def test_job_list_groups_phases_and_filters_by_current_job(self) -> None:
        from fastapi.testclient import TestClient

        from stt_to_subtitle.backend_api import create_backend_app

        with TemporaryDirectory() as directory:
            root = Path(directory)
            media_root = root / "media"
            media_root.mkdir()
            settings = BackendSettings(
                state_dir=root / "state",
                media_root=media_root,
                stt_base_url="http://runtime:8100",
                stt_token="",
            )
            with TestClient(create_backend_app(settings)) as client:
                service = client.app.state.orchestrator
                service.stop()
                service.store.create(
                    job_id="workflow-root",
                    source_rel="workflow.mp4",
                    force_overwrite=False,
                    options={},
                    operation="transcribe",
                )
                service.store.create(
                    job_id="workflow-draft",
                    source_rel="workflow.mp4",
                    force_overwrite=False,
                    options={"pipeline_parent_job_id": "workflow-root"},
                    operation="draft_translate",
                )
                service.store.create(
                    job_id="workflow-review",
                    source_rel="workflow.mp4",
                    force_overwrite=False,
                    options={"pipeline_parent_job_id": "workflow-draft"},
                    operation="review_translate",
                )
                service.store.create(
                    job_id="separate-root",
                    source_rel="workflow.mp4",
                    force_overwrite=False,
                    options={},
                    operation="transcribe",
                )
                response = client.get("/api/v1/jobs")
                filtered = client.get(
                    "/api/v1/jobs",
                    params={"operation": "review_translate"},
                )
                historical = client.get(
                    "/api/v1/jobs",
                    params={"operation": "draft_translate"},
                )
                paged = client.get("/api/v1/jobs", params={"limit": 1})

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["total"], 2)
        workflows = {
            item["workflow_root_job_id"]: item for item in payload["items"]
        }
        self.assertEqual(set(workflows), {"workflow-root", "separate-root"})
        self.assertEqual(workflows["workflow-root"]["id"], "workflow-review")
        self.assertNotIn("workflow_stages", workflows["workflow-root"])
        self.assertEqual(filtered.status_code, 200)
        self.assertEqual(filtered.json()["total"], 1)
        self.assertEqual(filtered.json()["items"][0]["id"], "workflow-review")
        self.assertEqual(historical.status_code, 200)
        self.assertEqual(historical.json()["total"], 0)
        self.assertEqual(paged.status_code, 200)
        self.assertEqual(paged.json()["total"], 2)
        self.assertEqual(len(paged.json()["items"]), 1)

    def test_completed_phase_filter_finds_results_while_later_steps_are_running(self) -> None:
        from fastapi.testclient import TestClient

        from stt_to_subtitle.backend_api import create_backend_app

        with TemporaryDirectory() as directory:
            root = Path(directory)
            media = root / "media"
            media.mkdir()
            settings = BackendSettings(
                state_dir=root / "state", media_root=media,
                stt_base_url="", stt_token="",
            )
            with TestClient(create_backend_app(settings)) as client:
                service = client.app.state.orchestrator
                service.stop()
                for job_id, operation, status, parent in (
                    ("transcribed", "transcribe", "transcription_completed", None),
                    ("root", "transcribe", "transcription_completed", None),
                    ("draft-running", "draft_translate", "translation_running", "root"),
                    ("queued", "transcribe", "queued", None),
                    ("draft-done", "draft_translate", "completed", None),
                    ("review-waiting", "review_translate", "transcribed", "draft-done"),
                    ("legacy", "full", "completed", None),
                ):
                    options = {"pipeline_parent_job_id": parent} if parent else {}
                    if job_id == "legacy":
                        options["translation_prompt"] = {"translation_mode": "draft_and_review"}
                    service.store.create(
                        job_id=job_id, source_rel=f"{parent or job_id}.mkv",
                        force_overwrite=False, operation=operation, options=options,
                    )
                    service.store.update(job_id, status=status)
                service.store.update("legacy", transcript_path="/synthetic/transcript.json")
                before = service.store.list_jobs(limit=None)
                transcription = client.get("/api/v1/jobs", params={
                    "completed_phase": "transcription",
                }).json()
                running = client.get("/api/v1/jobs", params={
                    "completed_phase": "transcription", "state": "running",
                }).json()
                draft = client.get("/api/v1/jobs", params={
                    "completed_phase": "draft_translation",
                }).json()
                review = client.get("/api/v1/jobs", params={
                    "completed_phase": "review_translation",
                }).json()
                paged = client.get("/api/v1/jobs", params={
                    "completed_phase": "transcription", "limit": 1, "offset": 1,
                }).json()
                invalid = client.get("/api/v1/jobs", params={"completed_phase": "unknown"})
                self.assertEqual(service.store.list_jobs(limit=None), before)

        self.assertEqual({item["id"] for item in transcription["items"]}, {
            "transcribed", "draft-running", "legacy",
        })
        self.assertEqual([item["id"] for item in running["items"]], ["draft-running"])
        self.assertEqual({item["id"] for item in draft["items"]}, {"review-waiting", "legacy"})
        self.assertEqual([item["id"] for item in review["items"]], ["legacy"])
        self.assertEqual(paged["total"], 3)
        self.assertEqual(len(paged["items"]), 1)
        self.assertEqual(invalid.status_code, 422)

    def test_job_list_filters_completed_legacy_translation_by_displayed_stage(
        self,
    ) -> None:
        from fastapi.testclient import TestClient

        from stt_to_subtitle.backend_api import create_backend_app

        with TemporaryDirectory() as directory:
            root = Path(directory)
            media_root = root / "media"
            media_root.mkdir()
            settings = BackendSettings(
                state_dir=root / "state",
                media_root=media_root,
                stt_base_url="http://runtime:8100",
                stt_token="",
            )
            with TestClient(create_backend_app(settings)) as client:
                service = client.app.state.orchestrator
                service.stop()
                for index in range(3):
                    job = service.store.create(
                        job_id=f"legacy-draft-{index}",
                        source_rel=f"legacy-{index}.mkv",
                        force_overwrite=False,
                        options={"translation_prompt": {"translation_mode": "draft_only"}},
                        operation="translate",
                    )
                    service.store.update(job.id, status="completed")
                for index in range(2):
                    job = service.store.create(
                        job_id=f"independent-draft-{index}",
                        source_rel=f"independent-{index}.mkv",
                        force_overwrite=False,
                        options={},
                        operation="draft_translate",
                    )
                    service.store.update(job.id, status="completed")
                review = service.store.create(
                    job_id="legacy-review",
                    source_rel="review.mkv",
                    force_overwrite=False,
                    options={"translation_prompt": {"translation_mode": "draft_and_review"}},
                    operation="full",
                )
                service.store.update(review.id, status="completed")

                completed = client.get("/api/v1/jobs", params={"state": "done"})
                drafts = client.get(
                    "/api/v1/jobs",
                    params={"state": "done", "phase": "draft_translation"},
                )
                independent = client.get(
                    "/api/v1/jobs",
                    params={"state": "done", "operation": "draft_translate"},
                )

        self.assertEqual(completed.json()["total"], 6)
        self.assertEqual(
            {item["id"] for item in drafts.json()["items"]},
            {
                "legacy-draft-0", "legacy-draft-1", "legacy-draft-2",
                "independent-draft-0", "independent-draft-1",
            },
        )
        self.assertEqual(drafts.json()["total"], 5)
        self.assertTrue(all(
            item["display_phase"] == "draft_translation"
            for item in drafts.json()["items"]
        ))
        self.assertEqual(independent.json()["total"], 2)

    def test_job_list_classifies_waiting_legacy_translation_from_prompt_mode(
        self,
    ) -> None:
        from fastapi.testclient import TestClient

        from stt_to_subtitle.backend_api import create_backend_app

        with TemporaryDirectory() as directory:
            root = Path(directory)
            media_root = root / "media"
            media_root.mkdir()
            settings = BackendSettings(
                state_dir=root / "state",
                media_root=media_root,
                stt_base_url="http://runtime:8100",
                stt_token="",
            )
            with TestClient(create_backend_app(settings)) as client:
                service = client.app.state.orchestrator
                service.stop()
                for mode in ("draft_only", "review_existing", "draft_and_review"):
                    job = service.store.create(
                        job_id=mode,
                        source_rel=f"{mode}.mkv",
                        force_overwrite=False,
                        options={"translation_prompt": {"translation_mode": mode}},
                        operation="full",
                    )
                    service.store.update(job.id, status="transcribed")

                results = {
                    phase: client.get(
                        "/api/v1/jobs",
                        params={"state": "waiting", "phase": phase},
                    ).json()
                    for phase in (
                        "draft_translation", "review_translation", "translation"
                    )
                }

        self.assertEqual(
            {phase: [item["id"] for item in result["items"]]
             for phase, result in results.items()},
            {
                "draft_translation": ["draft_only"],
                "review_translation": ["review_existing"],
                "translation": ["draft_and_review"],
            },
        )
        self.assertTrue(all(
            item["display_phase"] == phase
            for phase, result in results.items()
            for item in result["items"]
        ))

    def test_job_list_shows_review_waiting_when_its_draft_is_done(self) -> None:
        from fastapi.testclient import TestClient

        from stt_to_subtitle.backend_api import create_backend_app

        with TemporaryDirectory() as directory:
            root = Path(directory)
            media_root = root / "media"
            media_root.mkdir()
            settings = BackendSettings(
                state_dir=root / "state",
                media_root=media_root,
                stt_base_url="http://runtime:8100",
                stt_token="",
            )
            with TestClient(create_backend_app(settings)) as client:
                service = client.app.state.orchestrator
                service.stop()
                draft = service.store.create(
                    job_id="draft-done",
                    source_rel="workflow.mkv",
                    force_overwrite=False,
                    options={},
                    operation="draft_translate",
                )
                service.store.update(draft.id, status="completed")
                review = service.store.create(
                    job_id="review-waiting",
                    source_rel="workflow.mkv",
                    force_overwrite=False,
                    options={"pipeline_parent_job_id": draft.id},
                    operation="review_translate",
                )
                service.store.update(review.id, status="transcribed")

                current = client.get("/api/v1/jobs")
                waiting = client.get(
                    "/api/v1/jobs",
                    params={"phase": "review_translation", "state": "waiting"},
                )
                completed_draft = client.get(
                    "/api/v1/jobs",
                    params={"phase": "draft_translation", "state": "done"},
                )

        self.assertEqual(current.json()["total"], 1)
        self.assertEqual(current.json()["items"][0]["id"], "review-waiting")
        self.assertEqual(waiting.json()["total"], 1)
        self.assertEqual(completed_draft.json()["total"], 0)

    def test_job_detail_separates_duplicate_branch_from_primary_lineage(self) -> None:
        from fastapi.testclient import TestClient

        from stt_to_subtitle.backend_api import create_backend_app

        with TemporaryDirectory() as directory:
            root = Path(directory)
            media_root = root / "media"
            media_root.mkdir()
            (media_root / "sample.mp4").write_bytes(b"media")
            settings = BackendSettings(
                state_dir=root / "state",
                media_root=media_root,
                stt_base_url="http://runtime:8100",
                stt_token="",
            )
            with TestClient(create_backend_app(settings)) as client:
                service = client.app.state.orchestrator
                service.stop()
                service.store.create(
                    job_id="root",
                    source_rel="sample.mp4",
                    force_overwrite=False,
                    options={},
                    operation="transcribe",
                )
                service.store.create(
                    job_id="draft",
                    source_rel="sample.mp4",
                    force_overwrite=False,
                    options={"pipeline_parent_job_id": "root"},
                    operation="draft_translate",
                )
                service.store.create(
                    job_id="review-used",
                    source_rel="sample.mp4",
                    force_overwrite=False,
                    options={"pipeline_parent_job_id": "draft"},
                    operation="review_translate",
                )
                service.store.create(
                    job_id="external",
                    source_rel="sample.mp4",
                    force_overwrite=False,
                    options={"pipeline_parent_job_id": "review-used"},
                    operation="external_review",
                )
                service.store.create(
                    job_id="review-orphan",
                    source_rel="sample.mp4",
                    force_overwrite=False,
                    options={"pipeline_parent_job_id": "draft"},
                    operation="review_translate",
                )
                response = client.get("/api/v1/jobs/root")

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(
            [item["id"] for item in payload["workflow_jobs"]],
            ["root", "draft", "review-used", "external"],
        )
        self.assertEqual(
            [item["id"] for item in payload["workflow_history_jobs"]],
            ["review-orphan"],
        )

    def test_job_detail_summarizes_previous_subtitle_runs(self) -> None:
        from fastapi.testclient import TestClient

        from stt_to_subtitle.backend_api import create_backend_app

        with TemporaryDirectory() as directory:
            root = Path(directory)
            media_root = root / "media"
            media_root.mkdir()
            (media_root / "sample.mp4").write_bytes(b"media")
            (media_root / "sample.ko.srt").write_text(
                "1\n00:00:00,000 --> 00:00:01,000\nsubtitle\n",
                encoding="utf-8",
            )
            transcript_path = root / "old-transcript.json"
            transcript_path.write_text('{"segments": []}', encoding="utf-8")
            translation_path = root / "old-translation.json"
            translation_path.write_text('{"translations": []}', encoding="utf-8")
            settings = BackendSettings(
                state_dir=root / "state",
                media_root=media_root,
                stt_base_url="http://runtime:8100",
                stt_token="",
            )
            with TestClient(create_backend_app(settings)) as client:
                service = client.app.state.orchestrator
                service.stop()
                old_root = service.store.create(
                    job_id="old-root",
                    source_rel="sample.mp4",
                    force_overwrite=False,
                    is_test=True,
                    options={"backend": "whisperjav"},
                    operation="transcribe",
                )
                service.store.record_transcript_revision(
                    revision_id="old-transcript-revision",
                    job_id=old_root.id,
                    audio_revision_id=None,
                    remote_job_id="remote-old",
                    backend="whisperjav",
                    model_revision="ensemble-v2",
                    options_hash="options-old",
                    artifact_path=str(transcript_path),
                    content_hash="transcript-old",
                    origin="automatic",
                    status=None,
                    chunks_total=1,
                )
                service.store.update(
                    old_root.id,
                    transcript_path=str(transcript_path),
                    transcript_revision_id="old-transcript-revision",
                    status="transcription_completed",
                )
                old_render = service.store.create(
                    job_id="old-render",
                    source_rel="sample.mp4",
                    force_overwrite=False,
                    options={
                        "pipeline_parent_job_id": old_root.id,
                        "translation_prompt": {
                            "category_id": "variety",
                            "revision_number": 7,
                        },
                    },
                    operation="review_translate",
                )
                service.store.update(
                    old_render.id,
                    translation_path=str(translation_path),
                    status="completed",
                )
                generation = service.store.create_subtitle_generation(
                    generation_id="old-subtitle",
                    job_id=old_render.id,
                    translation_generation_id=None,
                    transcript_hash="transcript-old",
                    translation_hash="translation-old",
                    renderer_version="1",
                    render_hash="render-old",
                    srt_artifact_path="old.srt",
                    ass_artifact_path="old.ass",
                    srt_hash="srt-old",
                    ass_hash="ass-old",
                    origin="rendered",
                )
                service.store.publish_subtitle_generation(
                    generation["id"],
                    srt_path=str(media_root / "sample.ko.srt"),
                    ass_path=str(media_root / "sample.ko.ass"),
                )
                legacy = service.store.create(
                    job_id="legacy-subtitle",
                    source_rel="sample.mp4",
                    force_overwrite=False,
                    options={"backend": "whisperx"},
                    operation="full",
                )
                service.store.update(
                    legacy.id,
                    transcript_path=str(transcript_path),
                    translation_path=str(translation_path),
                    srt_path=str(media_root / "sample.ko.srt"),
                    ass_path=str(media_root / "sample.ko.ass"),
                    status="completed",
                )
                service.store.create(
                    job_id="current-root",
                    source_rel="sample.mp4",
                    force_overwrite=False,
                    options={"backend": "hybrid"},
                    operation="transcribe",
                )

                response = client.get("/api/v1/jobs/current-root")
                transcript = client.get(
                    "/api/v1/jobs/old-root/artifacts/transcript",
                    params={"inline": True},
                )
                translation = client.get(
                    "/api/v1/jobs/old-render/artifacts/translation",
                    params={"inline": True},
                )

        self.assertEqual(response.status_code, 200)
        histories = response.json()["previous_subtitle_workflows"]
        self.assertEqual(len(histories), 2)
        histories_by_root = {
            item["workflow_root_job_id"]: item for item in histories
        }
        summary = histories_by_root["old-root"]
        self.assertEqual(summary["workflow_root_job_id"], "old-root")
        self.assertEqual(summary["transcription_backend"], "whisperjav")
        self.assertEqual(summary["transcription_model_revision"], "ensemble-v2")
        self.assertEqual(summary["translation_prompt_name"], "버라이어티")
        self.assertEqual(summary["translation_prompt_version"], 7)
        self.assertTrue(summary["is_test"])
        self.assertEqual(summary["transcript_job_id"], "old-root")
        self.assertEqual(summary["translation_job_id"], "old-render")
        legacy_summary = histories_by_root["legacy-subtitle"]
        self.assertEqual(legacy_summary["transcription_backend"], "whisperx")
        self.assertIsNone(legacy_summary["transcription_model_revision"])
        self.assertEqual(legacy_summary["transcript_job_id"], "legacy-subtitle")
        self.assertEqual(legacy_summary["translation_job_id"], "legacy-subtitle")
        self.assertEqual(transcript.status_code, 200)
        self.assertTrue(transcript.headers["content-disposition"].startswith("inline;"))
        self.assertEqual(translation.status_code, 200)
        self.assertTrue(translation.headers["content-disposition"].startswith("inline;"))

    def test_dashboard_returns_recent_samples_for_each_large_state(self) -> None:
        from fastapi.testclient import TestClient

        from stt_to_subtitle.backend_api import create_backend_app

        with TemporaryDirectory() as directory:
            root = Path(directory)
            media_root = root / "media"
            media_root.mkdir()
            settings = BackendSettings(
                state_dir=root / "state",
                media_root=media_root,
                stt_base_url="http://runtime:8100",
                stt_token="",
            )
            with TestClient(create_backend_app(settings)) as client:
                service = client.app.state.orchestrator
                for index in range(5):
                    job = service.store.create(
                        job_id=f"stopped-{index}",
                        source_rel=f"movie-{index}.mkv",
                        force_overwrite=False,
                        options={},
                    )
                    service.store.update(
                        job.id,
                        status="blocked",
                        state="stopped",
                        reason_code="user_stop",
                        blocked_stage="extraction",
                    )
                dashboard = client.get("/api/v1/dashboard")

        self.assertEqual(dashboard.status_code, 200)
        self.assertEqual(dashboard.json()["state_counts"]["stopped"], 5)
        self.assertEqual(
            len(dashboard.json()["state_samples"]["stopped"]),
            3,
        )

    def test_dashboard_separates_terminal_operation_counts(self) -> None:
        from fastapi.testclient import TestClient

        from stt_to_subtitle.backend_api import create_backend_app

        with TemporaryDirectory() as directory:
            root = Path(directory)
            media_root = root / "media"
            media_root.mkdir()
            settings = BackendSettings(
                state_dir=root / "state",
                media_root=media_root,
                stt_base_url="http://runtime:8100",
                stt_token="",
            )
            with TestClient(create_backend_app(settings)) as client:
                service = client.app.state.orchestrator
                completed_jobs = (
                    ("audio", "extract", "audio_completed"),
                    ("transcription", "transcribe", "transcription_completed"),
                    ("subtitle", "full", "completed"),
                )
                for job_id, operation, completion_status in completed_jobs:
                    job = service.store.create(
                        job_id=job_id,
                        source_rel=f"{job_id}.mkv",
                        force_overwrite=False,
                        options={},
                        operation=operation,
                    )
                    service.store.update(job.id, status=completion_status)
                dashboard = client.get("/api/v1/dashboard")

        payload = dashboard.json()
        self.assertEqual(dashboard.status_code, 200)
        self.assertEqual(payload["state_counts"]["done"], 3)
        self.assertEqual(
            payload["completion_counts"],
            {"audio": 1, "transcription": 1, "subtitle": 1},
        )
        self.assertEqual(
            [job["id"] for job in payload["recent_completed"]],
            ["subtitle"],
        )

    def test_dashboard_describes_completed_job_models_prompt_and_timing(
        self,
    ) -> None:
        from fastapi.testclient import TestClient

        from stt_to_subtitle.backend_api import create_backend_app

        with TemporaryDirectory() as directory:
            root = Path(directory)
            media_root = root / "media"
            media_root.mkdir()
            settings = BackendSettings(
                state_dir=root / "state",
                media_root=media_root,
                stt_base_url="http://runtime:8100",
                stt_token="",
            )
            with TestClient(create_backend_app(settings)) as client:
                orchestrator = client.app.state.orchestrator
                orchestrator.stop()
                store = orchestrator.store
                job = store.create(
                    job_id="subtitle",
                    source_rel="subtitle.mkv",
                    force_overwrite=False,
                    options={
                        "backend": "whisperjav",
                        "translation_prompt": {
                            "category_id": "variety",
                            "category_name": "이 이름 대신 분류 ID를 사용",
                            "revision_number": 4,
                        },
                    },
                    operation="full",
                )
                store.record_transcript_revision(
                    revision_id="transcript-1",
                    job_id=job.id,
                    audio_revision_id=None,
                    remote_job_id="remote-1",
                    backend="whisperjav",
                    model_revision="ensemble-v2",
                    options_hash="options-hash",
                    artifact_path=str(root / "transcript.json"),
                    content_hash="transcript-hash",
                    origin="automatic",
                    status=None,
                    chunks_total=1,
                )
                for phase, event_code in (
                    ("transcription", "stage.started"),
                    ("transcription", "stage.completed"),
                    ("translation", "stage.started"),
                    ("translation", "stage.completed"),
                    ("render", "stage.started"),
                    ("render", "stage.completed"),
                ):
                    store.add_event(
                        job.id,
                        "info",
                        event_code,
                        event_code=event_code,
                        phase=phase,
                        attempt=1,
                    )
                with store._connect() as connection:
                    rows = connection.execute(
                        """
                        SELECT id FROM job_events
                        WHERE event_code IN ('stage.started', 'stage.completed')
                        ORDER BY id
                        """
                    ).fetchall()
                    for row, created_at in zip(
                        rows,
                        (100.0, 130.0, 200.0, 220.0, 300.0, 310.0),
                        strict=True,
                    ):
                        connection.execute(
                            "UPDATE job_events SET created_at = ? WHERE id = ?",
                            (created_at, int(row["id"])),
                        )
                store.update(job.id, status="completed")
                dashboard = client.get("/api/v1/dashboard")

        self.assertEqual(dashboard.status_code, 200)
        summary = dashboard.json()["recent_completed"][0][
            "completion_summary"
        ]
        self.assertEqual(summary["transcription_backend"], "whisperjav")
        self.assertEqual(
            summary["transcription_model_revision"],
            "ensemble-v2",
        )
        self.assertEqual(summary["translation_prompt_name"], "버라이어티")
        self.assertEqual(summary["translation_prompt_version"], 4)
        self.assertEqual(
            summary["started_at"],
            "1970-01-01T09:01:40.000+09:00",
        )
        self.assertEqual(
            summary["ended_at"],
            "1970-01-01T09:05:10.000+09:00",
        )
        self.assertEqual(summary["processing_seconds"], 60.0)
        self.assertEqual(summary["timing_source"], "events")

    def test_manages_external_transcriber_without_exposing_its_token(self) -> None:
        from fastapi.testclient import TestClient

        from stt_to_subtitle.backend_api import create_backend_app

        with TemporaryDirectory() as directory:
            root = Path(directory)
            media_root = root / "media"
            media_root.mkdir()
            settings = BackendSettings(
                state_dir=root / "state",
                media_root=media_root,
                stt_base_url="http://runtime:8100",
                stt_token="",
            )
            with TestClient(create_backend_app(settings)) as client:
                created = client.post(
                    "/api/v1/transcribers",
                    json={
                        "name": "GPU Transcriber 02",
                        "base_url": "http://runtime-02.test:8100",
                        "token": "secret-runtime-token",
                        "capacity": 2,
                        "resource_group_id": "gpu-node-02",
                        "kotoba_batch_size": 4,
                        "whisperx_batch_size": 16,
                        "enabled": False,
                    },
                )
                runtime_id = created.json()["id"]
                listed = client.get("/api/v1/transcribers")
                builtin_updated = client.put(
                    "/api/v1/transcribers/builtin",
                    json={
                        "name": "기본 전사 서버",
                        "base_url": "http://runtime:8100",
                        "enabled": True,
                        "capacity": 1,
                        "resource_group_id": "gpu-main",
                        "kotoba_batch_size": 8,
                        "whisperx_batch_size": 24,
                    },
                )
                deleted = client.delete(f"/api/v1/transcribers/{runtime_id}")

        self.assertEqual(created.status_code, 201)
        self.assertTrue(created.json()["token_configured"])
        self.assertEqual(created.json()["kotoba_batch_size"], 4)
        self.assertEqual(created.json()["whisperx_batch_size"], 16)
        self.assertEqual(created.json()["resource_group_id"], "gpu-node-02")
        self.assertNotIn("token", created.json())
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(listed.json()["total"], 2)
        self.assertEqual(builtin_updated.status_code, 200)
        self.assertEqual(
            builtin_updated.json()["resource_group_id"],
            "gpu-main",
        )
        self.assertEqual(builtin_updated.json()["kotoba_batch_size"], 8)
        self.assertEqual(builtin_updated.json()["whisperx_batch_size"], 24)
        self.assertEqual(deleted.status_code, 204)

    def test_media_api_applies_display_rules_and_actor_profiles(self) -> None:
        from fastapi.testclient import TestClient

        from stt_to_subtitle.backend_api import create_backend_app

        with TemporaryDirectory() as directory:
            root = Path(directory)
            media_root = root / "media"
            actor = media_root / "av" / "japan" / "Actor"
            title = actor / "ABC-001"
            (actor / ".actors").mkdir(parents=True)
            title.mkdir()
            (actor / ".actors" / "Actor.jpg").write_bytes(b"profile")
            (title / "ABC-001.mp4").write_bytes(b"media")
            settings = BackendSettings(
                state_dir=root / "state",
                media_root=media_root,
                stt_base_url="http://runtime:8100",
                stt_token="",
            )
            with TestClient(create_backend_app(settings)) as client:
                actor_listing = client.get(
                    "/api/v1/media",
                    params={"folder": "av/japan"},
                )
                media_listing = client.get(
                    "/api/v1/media",
                    params={"folder": "av/japan/Actor"},
                )

        self.assertEqual(actor_listing.status_code, 200)
        self.assertEqual(
            actor_listing.json()["folders"][0]["actor_image_path"],
            "av/japan/Actor/.actors/Actor.jpg",
        )
        self.assertEqual(media_listing.status_code, 200)
        self.assertEqual(media_listing.json()["folders"], [])
        self.assertEqual(
            media_listing.json()["files"][0]["path"],
            "av/japan/Actor/ABC-001/ABC-001.mp4",
        )
        self.assertEqual(
            media_listing.json()["files"][0]["display_path"],
            "av/japan/Actor/ABC-001.mp4",
        )

    def test_media_api_distinguishes_system_and_external_subtitles(self) -> None:
        from fastapi.testclient import TestClient

        from stt_to_subtitle.backend_api import create_backend_app

        with TemporaryDirectory() as directory:
            root = Path(directory)
            media_root = root / "media"
            media_root.mkdir()
            (media_root / "sample.mp4").write_bytes(b"media")
            (media_root / "sample.ko.srt").write_text("system", encoding="utf-8")
            (media_root / "sample.ass").write_text("external", encoding="utf-8")
            (media_root / "untracked.mp4").write_bytes(b"media")
            (media_root / "untracked.ko.srt").write_text(
                "unknown",
                encoding="utf-8",
            )
            settings = BackendSettings(
                state_dir=root / "state",
                media_root=media_root,
                stt_base_url="http://runtime:8100",
                stt_token="",
            )
            with TestClient(create_backend_app(settings)) as client:
                service = client.app.state.orchestrator
                service.stop()
                service.store.create(
                    job_id="subtitle-job",
                    source_rel="sample.mp4",
                    force_overwrite=False,
                    options={},
                )
                generation = service.store.create_subtitle_generation(
                    generation_id="subtitle-generation",
                    job_id="subtitle-job",
                    translation_generation_id=None,
                    transcript_hash="transcript",
                    translation_hash="translation",
                    renderer_version="1",
                    render_hash="render",
                    srt_artifact_path="subtitle.srt",
                    ass_artifact_path="subtitle.ass",
                    srt_hash="srt",
                    ass_hash="ass",
                    origin="rendered",
                )
                service.store.publish_subtitle_generation(
                    generation["id"],
                    srt_path=str(media_root / "sample.ko.srt"),
                    ass_path=str(media_root / "sample.ko.ass"),
                )
                response = client.get("/api/v1/media")

        self.assertEqual(response.status_code, 200)
        files = {
            item["path"]: item for item in response.json()["files"]
        }
        media = files["sample.mp4"]
        self.assertTrue(media["has_system_subtitle"])
        self.assertFalse(media["has_untracked_subtitle"])
        self.assertTrue(media["has_external_subtitle"])
        self.assertEqual(media["external_subtitle_formats"], ["ass"])
        self.assertEqual(media["latest_subtitle_job_id"], "subtitle-job")
        untracked = files["untracked.mp4"]
        self.assertFalse(untracked["has_system_subtitle"])
        self.assertTrue(untracked["has_untracked_subtitle"])
        self.assertIsNone(untracked["latest_subtitle_job_id"])

    def test_media_api_exposes_completed_transcription_job(self) -> None:
        from fastapi.testclient import TestClient

        from stt_to_subtitle.backend_api import create_backend_app

        with TemporaryDirectory() as directory:
            root = Path(directory)
            media_root = root / "media"
            media_root.mkdir()
            (media_root / "completed.mp4").write_bytes(b"media")
            (media_root / "pending.mp4").write_bytes(b"media")
            settings = BackendSettings(
                state_dir=root / "state",
                media_root=media_root,
                stt_base_url="http://runtime:8100",
                stt_token="",
            )
            with TestClient(create_backend_app(settings)) as client:
                service = client.app.state.orchestrator
                service.stop()
                job = service.store.create(
                    job_id="completed-transcription",
                    source_rel="completed.mp4",
                    force_overwrite=False,
                    options={"backend": "hybrid"},
                    operation="transcribe",
                )
                service.store.update(
                    job.id,
                    status="transcription_completed",
                )

                response = client.get("/api/v1/media")
                duplicate = client.post(
                    "/api/v1/jobs",
                    json={
                        "source_rels": ["completed.mp4"],
                        "operation": "transcribe",
                        "options": {"backend": "hybrid"},
                    },
                )

        self.assertEqual(response.status_code, 200)
        files = {
            item["path"]: item for item in response.json()["files"]
        }
        completed = files["completed.mp4"]
        self.assertEqual(
            completed["latest_transcription_job_id"],
            "completed-transcription",
        )
        self.assertEqual(
            completed["latest_transcription_job_status"],
            "transcription_completed",
        )
        self.assertTrue(completed["has_completed_transcription"])
        self.assertFalse(completed["can_start_transcription"])
        self.assertEqual(
            completed["transcription_registration_blocker"],
            "completed",
        )
        pending = files["pending.mp4"]
        self.assertIsNone(pending["latest_transcription_job_id"])
        self.assertFalse(pending["has_completed_transcription"])
        self.assertTrue(pending["can_start_transcription"])
        self.assertIsNone(pending["transcription_registration_blocker"])
        self.assertEqual(duplicate.status_code, 400)
        self.assertIn("전사가 이미 완료", duplicate.json()["detail"])
        self.assertIn("작업 상세", duplicate.json()["detail"])

    def test_media_api_pages_folders_without_hiding_the_total(self) -> None:
        from fastapi.testclient import TestClient

        from stt_to_subtitle.backend_api import create_backend_app

        with TemporaryDirectory() as directory:
            root = Path(directory)
            media_root = root / "media"
            for name in ("alpha", "bravo", "charlie"):
                (media_root / name).mkdir(parents=True)
            settings = BackendSettings(
                state_dir=root / "state",
                media_root=media_root,
                stt_base_url="http://runtime:8100",
                stt_token="",
            )
            with TestClient(create_backend_app(settings)) as client:
                response = client.get(
                    "/api/v1/media",
                    params={"folder_offset": 1, "folder_limit": 1},
                )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["folder_total"], 3)
        self.assertEqual(response.json()["folder_offset"], 1)
        self.assertEqual(response.json()["folder_limit"], 1)
        self.assertEqual(
            [folder["name"] for folder in response.json()["folders"]],
            ["bravo"],
        )


if __name__ == "__main__":
    unittest.main()
