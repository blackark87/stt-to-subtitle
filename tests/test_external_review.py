import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import requests

from stt_to_subtitle.backend_config import BackendSettings
from stt_to_subtitle.contracts import TRANSLATION_SCHEMA_VERSION, validate_transcript
from stt_to_subtitle.job_store import JobStore, PipelineJob
from stt_to_subtitle.orchestrator import SubtitleOrchestrator, _canonical_payload_hash
from stt_to_subtitle.files import sha256_file
from stt_to_subtitle.service_clients import ExternalServiceError, RetryingJSONClient
from stt_to_subtitle.transcript_review import AUTOMATIC_REVIEW_OPTION


class ExternalReviewTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.media = self.root / "media"
        self.media.mkdir()
        self.orchestrator = SubtitleOrchestrator(BackendSettings(
            state_dir=self.root / "state",
            media_root=self.media,
            stt_base_url="",
            stt_token="",
        ))
        self.addCleanup(self.orchestrator.stop)

    def ready_profile(self, provider: str) -> None:
        self.orchestrator.store.save_external_model_profile(
            provider=provider, base_url="https://provider.test/v1",
            credential="test-secret", region="", selected_model="model-a",
            models=["model-a", "model-b"], status="ready",
        )

    def check_provider_request(self, provider: str, request: Mock) -> None:
        request.assert_called_once()
        payload = request.call_args.kwargs["json"]
        self.assertEqual(payload["response_format"]["type"], "json_schema")
        self.assertEqual(request.call_args.kwargs["headers"]["Authorization"], "Bearer test-secret")
        self.assertNotIn("test-secret", json.dumps(payload))
        if provider == "venice":
            self.assertEqual(request.call_args.args[1], "https://api.venice.ai/api/v1/chat/completions")
            self.assertNotIn("provider", payload)
            self.assertNotIn("reasoning_effort", payload)
            self.assertNotIn("X-OpenRouter-Metadata", request.call_args.kwargs["headers"])
            self.assertEqual(payload["venice_parameters"], {
                "include_venice_system_prompt": False,
                "strip_thinking_response": True,
            })
        else:
            self.assertEqual(request.call_args.args[1], "https://openrouter.ai/api/v1/chat/completions")
            self.assertNotIn("venice_parameters", payload)

    def completed_source(
        self, job_id: str, *, operation: str = "draft_translate", segment_count: int = 1
    ) -> PipelineJob:
        (self.media / f"{job_id}.mkv").write_bytes(b"synthetic")
        prompt = self.orchestrator._prompt_snapshot_for_mode(
            self.orchestrator._prompt_snapshot("jav"), "draft_only"
        )
        job = self.orchestrator.store.create(
            job_id=job_id, source_rel=f"{job_id}.mkv", force_overwrite=False,
            operation=operation, options={"translation_prompt": prompt},
        )
        transcript = {
            "schema_version": 1, "job_id": job.id,
            "segments": [{
                "id": f"segment-{index + 1}", "start": index, "end": index + 1,
                "speaker": "SPEAKER_00", "text": "こんにちは",
            } for index in range(segment_count)],
        }
        path = self.root / f"{job_id}.json"
        path.write_text(json.dumps(transcript), encoding="utf-8")
        self.orchestrator.store.update(
            job.id, status="transcription_completed" if operation == "transcribe" else "completed",
            transcript_path=str(path),
        )
        job = self.orchestrator.store.get(job.id)
        if operation == "transcribe":
            return job
        return self.save_translation(job, "초벌")

    def completed_review(self, job_id: str, *, segment_count: int = 1) -> PipelineJob:
        draft = self.completed_source(job_id, segment_count=segment_count)
        generation = self.orchestrator.store.latest_translation_generation(draft.id)
        prompt = self.orchestrator._prompt_snapshot_for_mode(
            draft.options["translation_prompt"], "review_existing",
            review_source_generation_id=generation["id"],
        )
        review = self.orchestrator._create_independent_translation_job(
            draft, operation="review_translate", prompt_snapshot=prompt,
            execution_mode="live", input_translation_generation_id=generation["id"],
        )
        self.orchestrator.store.update(review.id, status="completed")
        return self.save_translation(self.orchestrator.store.get(review.id), "두번째")

    def save_translation(self, job: PipelineJob, text: str) -> PipelineJob:
        transcript = json.loads(Path(job.transcript_path).read_text(encoding="utf-8"))
        prompt = job.options["translation_prompt"]
        generation = self.orchestrator._create_translation_generation(
            job, transcript, prompt, origin="manual"
        )
        self.orchestrator.store.save_translation_batch(
            generation["id"], batch_index=0, generation_attempt=0, kind="manual",
            items=self.orchestrator._translation_item_records(
                validate_transcript(transcript), [
                    {"id": segment["id"], "text": text}
                    for segment in transcript["segments"]
                ]
            ),
        )
        self.orchestrator.store.complete_translation_generation(
            generation["id"], [segment["id"] for segment in transcript["segments"]]
        )
        return job

    def test_external_providers_review_and_publish_without_local_servers(self) -> None:
        for provider in ("openrouter", "venice"):
            with self.subTest(provider=provider):
                self.ready_profile(provider)
                source = self.completed_review(provider)
                review = self.orchestrator.create_external_review_jobs(
                    [source.id], provider=provider, model="model-a", replace_subtitles=True,
                )[0]
                self.assertEqual(review.operation, "external_review")
                self.assertEqual(review.options["external_model"], {
                    "provider": provider, "model": "model-a",
                })
                self.assertEqual(self.orchestrator.store.get(source.id), source)
                self.assertFalse(self.orchestrator.translation_server_configured)
                # Changing the profile default must not reroute a queued job.
                self.orchestrator.select_external_model(provider, "model-b")
                response = requests.Response()
                response.status_code = 200
                translations = {"translations": [{"id": "segment-1", "text": "교정"}]}
                response._content = json.dumps({"choices": [{"message": {
                    "content": json.dumps(translations),
                }}]}).encode()
                self.orchestrator.store.update(review.id, status="translation_running")
                with (
                    patch.object(RetryingJSONClient, "request", return_value=response) as request,
                    patch.object(self.orchestrator, "_make_translation_client") as local,
                ):
                    self.orchestrator._translate(self.orchestrator.store.get(review.id))
                local.assert_not_called()
                self.assertEqual(request.call_args.kwargs["json"]["model"], "model-a")
                payload = request.call_args.kwargs["json"]
                self.check_provider_request(provider, request)
                self.assertIn("초벌", json.dumps(payload, ensure_ascii=False))
                self.assertIn("두번째", json.dumps(payload, ensure_ascii=False))
                self.assertEqual(payload["max_tokens"], 16384)
                generation = self.orchestrator.store.latest_translation_generation(review.id)
                self.assertEqual(generation["model"], "model-a")
                self.assertEqual(generation["endpoint_key"], f"external:{provider}")
                self.orchestrator.store.update(review.id, status="rendering")
                self.orchestrator._render(self.orchestrator.store.get(review.id))
                self.assertTrue(self.orchestrator.store.list_subtitle_generations(review.id)[-1]["is_published"])
                for extension in ("srt", "ass"):
                    self.assertIn("교정", (self.media / f"{provider}.ko.{extension}").read_text())
                artifacts = Path(self.orchestrator.store.get(review.id).translation_path).read_text()
                self.assertNotIn("test-secret", artifacts)

    def test_external_review_requires_completed_second_pass_and_verified_model(self) -> None:
        self.ready_profile("openrouter")
        source = self.completed_source("draft")
        for provider, model in (
            ("openrouter", "model-a"), ("openrouter", "missing"), ("venice", "model-a"),
        ):
            with self.subTest(provider=provider, model=model), self.assertRaises(ValueError):
                self.orchestrator.create_external_review_jobs(
                    [source.id], provider=provider, model=model,
                )
        self.assertEqual(self.orchestrator.store.list_jobs(), [source])

    def test_local_draft_does_not_wait_for_transcript_review_or_use_external_models(self) -> None:
        local = self.orchestrator._translation_routing.stores["draft"]
        local.update("builtin", name="local", base_url="http://local.test/v1", token="", enabled=True, capacity=1)
        local.save_models("builtin", ["local-model"])
        self.orchestrator._refresh_translation_circuit_from_routing()
        source = self.completed_source("first", operation="transcribe")
        second = self.completed_source("pending", operation="transcribe")
        self.orchestrator.store.update(second.id, options_json=json.dumps({
            AUTOMATIC_REVIEW_OPTION: {"provider": "venice", "model": "reviewer"},
        }))
        with (
            patch.object(self.orchestrator, "_model_profile") as profile,
            patch.object(self.orchestrator.transcript_reviews, "view", side_effect=AssertionError),
            patch.object(RetryingJSONClient, "request", side_effect=self.echo_translation) as request,
        ):
            drafts = self.orchestrator.create_phase_translation_jobs(
                [source.id, second.id], prompt_category_id="jav", stage="draft",
            )
            self.assertEqual(len(drafts), 2)
            for draft in drafts:
                self.assertNotIn("external_model", draft.options)
                self.assertNotIn(AUTOMATIC_REVIEW_OPTION, draft.options)
            draft = drafts[1]
            request.assert_not_called()
            self.orchestrator.store.update(draft.id, status="translation_running")
            self.orchestrator._translate(self.orchestrator.store.get(draft.id))
            request.assert_called_once()
            self.assertEqual(request.call_args.args, ("POST", "http://local.test/v1/chat/completions"))
            self.assertEqual(request.call_args.kwargs["json"]["model"], "local-model")
            profile.assert_not_called()

    def test_local_review_does_not_require_a_draft_server(self) -> None:
        local = self.orchestrator._translation_routing.stores["review"]
        local.update("builtin", name="local", base_url="http://review.test/v1", token="", enabled=True, capacity=1)
        local.save_models("builtin", ["review-model"])
        source = self.completed_source("draft")
        review = self.orchestrator.create_phase_translation_jobs(
            [source.id], prompt_category_id="jav", stage="review",
        )[0]
        self.assertNotIn("external_model", review.options)
        self.orchestrator.store.update(review.id, status="translation_running")
        with (
            patch.object(self.orchestrator, "_model_profile", side_effect=AssertionError),
            patch.object(RetryingJSONClient, "request", side_effect=self.echo_translation) as request,
        ):
            self.orchestrator._translate(self.orchestrator.store.get(review.id))
        request.assert_called_once()
        self.assertEqual(request.call_args.args, ("POST", "http://review.test/v1/chat/completions"))
        self.assertEqual(request.call_args.kwargs["json"]["model"], "review-model")

    def test_rejects_incomplete_or_unverified_selection(self) -> None:
        self.ready_profile("openrouter")
        for stage, provider, model in (
            ("draft", "openrouter", None),
            ("review", "openrouter", None),
            ("review", None, "model-a"),
            ("review", "openrouter", "missing"),
            ("review", "venice", "model-a"),
        ):
            with self.subTest(stage=stage, provider=provider, model=model):
                with self.assertRaises(ValueError):
                    self.orchestrator.create_phase_translation_jobs(
                        ["source"], prompt_category_id="jav", stage=stage,
                        provider=provider, model=model,
                    )
        self.assertEqual(self.orchestrator.store.list_jobs(), [])

    def test_external_first_pass_uses_selected_prompt_and_publishes_subtitles(self) -> None:
        for provider in ("openrouter", "venice"):
            with self.subTest(provider=provider):
                self.ready_profile(provider)
                source = self.completed_source(provider, operation="transcribe")
                draft = self.orchestrator.create_phase_translation_jobs(
                    [source.id], prompt_category_id="jav", stage="draft",
                    provider=provider, model="model-a",
                )[0]
                self.assertFalse(self.orchestrator.translation_server_configured)
                self.assertEqual(draft.options["external_model"], {
                    "provider": provider, "model": "model-a",
                })
                translated = {"translations": [{"id": "segment-1", "text": "초벌"}]}
                response = requests.Response()
                response.status_code = 200
                response._content = json.dumps({"choices": [{"message": {
                    "content": json.dumps(translated),
                }}]}).encode()
                self.orchestrator.store.update(draft.id, status="translation_running")
                with (
                    patch.object(RetryingJSONClient, "request", return_value=response) as request,
                    patch.object(self.orchestrator, "_make_translation_client") as local,
                ):
                    self.orchestrator._translate(self.orchestrator.store.get(draft.id))
                local.assert_not_called()
                payload = request.call_args.kwargs["json"]
                self.check_provider_request(provider, request)
                self.assertEqual(payload["messages"][0], {
                    "role": "system",
                    "content": draft.options["translation_prompt"]["translation_prompt"],
                })
                self.assertEqual(payload["max_tokens"], 16384)
                self.orchestrator.store.update(draft.id, status="rendering")
                self.orchestrator._render(self.orchestrator.store.get(draft.id))
                saved = self.orchestrator.store.get(draft.id)
                self.assertEqual(saved.status, "completed")
                self.assertTrue(self.orchestrator.store.list_subtitle_generations(draft.id)[-1]["is_published"])
                for ext in ("srt", "ass"):
                    path = self.media / f"{provider}.ko.{ext}"
                    self.assertEqual(Path(getattr(saved, f"{ext}_path")), path)
                    self.assertIn("초벌", path.read_text(encoding="utf-8"))
                    self.assertFalse((self.media / f"{provider}.ko.draft.{ext}").exists())
                self.assertEqual(self.orchestrator.store.get(source.id), source)

    def test_second_pass_uses_phase_prompt_and_publishes_without_comparison(self) -> None:
        for provider in ("openrouter", "venice"):
            with self.subTest(provider=provider):
                self.ready_profile(provider)
                source = self.completed_source(provider)
                job = self.orchestrator.create_phase_translation_jobs(
                    [source.id], prompt_category_id="jav", stage="review",
                    provider=provider, model="model-a",
                )[0]
                self.assertEqual(job.operation, "review_translate")
                self.assertNotIn("replace_subtitles_after_review", job.options)
                store = self.orchestrator.store
                store.update(job.id, status="translation_running")
                with (
                    patch.object(requests.Session, "request", side_effect=self.echo_translation) as request,
                    patch.object(self.orchestrator, "_make_translation_client", side_effect=AssertionError),
                    patch.object(self.orchestrator, "_external_comparison_translations", side_effect=AssertionError),
                ):
                    self.orchestrator._translate(store.get(job.id))
                self.check_provider_request(provider, request)
                messages = request.call_args.kwargs["json"]["messages"]
                self.assertEqual(messages[0]["content"], self.orchestrator._prompt_snapshot("jav")["review_prompt"])
                self.assertIn("초벌", messages[1]["content"])
                route = next(e["payload"] for e in store.events(job.id) if e["event_code"] == "translation.route.selected")
                timing = next(e["payload"] for e in store.events(job.id) if e["event_code"] == "translation.pass.measured")
                self.assertEqual(timing["pass"], "review")
                self.assertTrue(route["review_pass"])
                self.assertTrue(route["external_model"])
                self.assertFalse(route["external_review"])
                store.update(job.id, status="rendering")
                self.orchestrator._render(store.get(job.id))
                self.assertIsNotNone(store.published_subtitle_generation(job.id))
                self.assertFalse(any(item.operation == "external_review" for item in store.list_jobs()))

    def test_interrupted_translation_can_switch_routes_without_changing_stage(self) -> None:
        self.ready_profile("venice")
        local = self.orchestrator._translation_routing.stores["draft"]
        local.update("builtin", name="local", base_url="http://draft.test/v1", token="", enabled=True, capacity=1)
        local.save_models("builtin", ["draft-model"])
        self.orchestrator._refresh_translation_circuit_from_routing()
        source = self.completed_source("switch", operation="transcribe")
        job = self.orchestrator.create_phase_translation_jobs(
            [source.id], prompt_category_id="jav", stage="draft",
        )[0]
        store = self.orchestrator.store
        store.update(job.id, status="blocked")
        external = self.orchestrator.reconfigure_interrupted_translation(
            job.id, provider="venice", model="model-a",
        )
        self.assertEqual(external.operation, "draft_translate")
        self.assertEqual(external.options["external_model"]["provider"], "venice")
        store.update(job.id, status="blocked")
        retained = self.orchestrator.retry(job.id)
        self.assertEqual(retained.options["external_model"], external.options["external_model"])
        store.update(job.id, status="blocked")
        restored = self.orchestrator.reconfigure_interrupted_translation(job.id, use_translation_server=True)
        self.assertEqual(restored.operation, "draft_translate")
        self.assertNotIn("external_model", restored.options)
        self.assertNotIn("external_translation_batch", restored.options)
        store.update(job.id, status="translation_running")
        with patch.object(RetryingJSONClient, "request", side_effect=self.echo_translation) as request:
            self.orchestrator._translate(store.get(job.id))
        self.assertEqual(request.call_args.args, ("POST", "http://draft.test/v1/chat/completions"))

    @staticmethod
    def echo_translation(_method, _url, **kwargs):
        source = json.loads(kwargs["json"]["messages"][1]["content"])
        items = [{"id": item["id"], "text": "번역"} for item in source["target_segments"]]
        response = Mock(status_code=200)
        response.json.return_value = {"choices": [{"message": {
            "content": json.dumps({"translations": items}),
        }}]}
        return response

    def test_external_review_batches_120_segments(self) -> None:
        self.ready_profile("openrouter")
        source = self.completed_review("long", segment_count=241)
        job = self.orchestrator.create_external_review_jobs(
            [source.id], provider="openrouter", model="model-a",
        )[0]
        self.assertEqual(job.options["external_translation_batch"], {
            "max_segments": 120, "max_characters": 24000, "max_output_tokens": 16384,
        })
        self.orchestrator.store.update(job.id, status="translation_running")
        with patch.object(RetryingJSONClient, "request", side_effect=self.echo_translation) as request:
            self.orchestrator._translate(self.orchestrator.store.get(job.id))
        self.assertEqual([
            len(json.loads(call.kwargs["json"]["messages"][1]["content"])["target_segments"])
            for call in request.call_args_list
        ], [120, 120, 1])
        self.assertTrue(all(call.kwargs["json"]["max_tokens"] == 16384 for call in request.call_args_list))
        generation = self.orchestrator.store.latest_translation_generation(job.id)
        self.assertEqual(len(self.orchestrator.store.translation_items(generation["id"])), 241)

    def test_legacy_external_job_reuses_generation_and_30_segment_checkpoints(self) -> None:
        self.ready_profile("openrouter")
        source = self.completed_review("legacy", segment_count=61)
        job = self.orchestrator.create_external_review_jobs(
            [source.id], provider="openrouter", model="model-a",
        )[0]
        options = dict(job.options)
        options.pop("external_translation_batch")
        self.orchestrator.store.update(job.id, options_json=json.dumps(options), status="translation_running")
        job = self.orchestrator.store.get(job.id)
        transcript = json.loads(Path(job.transcript_path).read_text())
        prompt = options["translation_prompt"]
        generation = self.orchestrator._create_translation_generation(
            job, transcript, prompt, origin="automatic", model="model-a", endpoint_key="external:openrouter",
        )
        self.assertEqual(generation["config_hash"], _canonical_payload_hash({
            "schema_version": TRANSLATION_SCHEMA_VERSION,
            "transcript_hash": sha256_file(Path(job.transcript_path)),
            "prompt_hash": _canonical_payload_hash(prompt),
            "endpoint_key": "external:openrouter", "model": "model-a",
            "request_options": "external-provider-defaults", "source_language": "ja", "target_language": "ko",
            "batch_segments": 30, "batch_characters": 6000,
        }))
        self.orchestrator.store.save_translation_batch(
            generation["id"], batch_index=0, generation_attempt=0, kind="remote",
            items=self.orchestrator._translation_item_records(
                validate_transcript(transcript), [
                    {"id": item["id"], "text": "기존 번역"} for item in transcript["segments"][:30]
                ],
            ),
        )
        with patch.object(RetryingJSONClient, "request", side_effect=self.echo_translation) as request:
            self.orchestrator._translate(job)
        self.assertEqual([
            len(json.loads(call.kwargs["json"]["messages"][1]["content"])["target_segments"])
            for call in request.call_args_list
        ], [30, 1])
        self.assertTrue(all(call.kwargs["json"]["max_tokens"] == 4096 for call in request.call_args_list))
        latest = self.orchestrator.store.latest_translation_generation(job.id)
        self.assertEqual(latest["id"], generation["id"])
        items = self.orchestrator.store.translation_items(latest["id"])
        self.assertEqual(len(items), 61)
        self.assertTrue(all(item["text"] == "기존 번역" for item in items[:30]))

    def test_each_stage_uses_only_its_own_model_and_timing_label(self) -> None:
        self.ready_profile("venice")
        self.ready_profile("openrouter")
        store = self.orchestrator.store
        local = self.orchestrator._translation_routing.stores["review"]
        local.update("builtin", name="local", base_url="http://review.test/v1", token="", enabled=True, capacity=1)
        local.save_models("builtin", ["review-model"])
        self.orchestrator._refresh_translation_circuit_from_routing()

        def run(job: PipelineJob, expected_pass: str, url: str) -> None:
            store.update(job.id, status="translation_running")
            with patch.object(requests.Session, "request", side_effect=self.echo_translation) as request:
                self.orchestrator._translate(store.get(job.id))
            request.assert_called_once()
            self.assertEqual(request.call_args.args, ("POST", url + "/chat/completions"))
            self.assertEqual([
                event["payload"]["pass"] for event in store.events(job.id)
                if event["event_code"] == "translation.pass.measured"
            ], [expected_pass])
            store.update(job.id, status="rendering")
            self.orchestrator._render(store.get(job.id))

        source = self.completed_source("mixed", operation="transcribe")
        draft = self.orchestrator.create_phase_translation_jobs(
            [source.id], prompt_category_id="jav", stage="draft", provider="venice", model="model-a",
        )[0]
        run(draft, "draft", "https://api.venice.ai/api/v1")
        second = self.orchestrator.create_phase_translation_jobs(
            [draft.id], prompt_category_id="jav", stage="review",
        )[0]
        self.assertNotIn("external_model", second.options)
        self.assertNotIn("external_translation_batch", second.options)
        run(second, "review", "http://review.test/v1")
        self.assertEqual(len(store.list_jobs()), 3)
        comparison = self.orchestrator.create_external_review_jobs(
            [second.id], provider="openrouter", model="model-a",
        )[0]
        run(comparison, "external_review", "https://openrouter.ai/api/v1")
        self.assertEqual(store.published_subtitle_generation(comparison.id)["job_id"], second.id)
        self.assertFalse(store.list_subtitle_generations(comparison.id)[-1]["is_published"])

    def test_restart_external_second_pass_retains_draft_input_and_prompt(self) -> None:
        self.ready_profile("openrouter")
        draft = self.completed_source("restart-second")
        review = self.orchestrator.create_phase_translation_jobs(
            [draft.id], prompt_category_id="jav", stage="review",
            provider="openrouter", model="model-a",
        )[0]
        store = self.orchestrator.store
        store.update(review.id, status="translation_running")
        with patch.object(requests.Session, "request", side_effect=self.echo_translation):
            self.orchestrator._translate(store.get(review.id))
        store.update(review.id, status="rendering")
        self.orchestrator._render(store.get(review.id))
        restarted = self.orchestrator.restart_translation(review.id, model="model-b", upstream_provider="wafer")
        self.assertEqual(restarted.operation, "review_translate")
        self.assertEqual(restarted.options["external_model"], {
            "provider": "openrouter", "model": "model-b", "upstream_provider": "wafer",
        })
        self.assertEqual(restarted.options["translation_prompt"], review.options["translation_prompt"])
        self.assertEqual(
            restarted.options["input_translation_generation_id"],
            store.latest_translation_generation(draft.id)["id"],
        )

    def test_restart_changes_model_pins_provider_and_preserves_previous_result(self) -> None:
        self.ready_profile("openrouter")
        source = self.completed_review("pinned-restart", segment_count=241)
        job = self.orchestrator.create_external_review_jobs(
            [source.id], provider="openrouter", model="model-a",
        )[0]
        self.orchestrator.store.update(job.id, status="translation_running")
        with patch.object(RetryingJSONClient, "request", side_effect=self.echo_translation):
            self.orchestrator._translate(self.orchestrator.store.get(job.id))
        self.orchestrator.store.update(job.id, status="rendering")
        self.orchestrator._render(self.orchestrator.store.get(job.id))
        previous = self.orchestrator.store.latest_translation_generation(job.id)
        with self.assertRaisesRegex(ValueError, "목록에 있는 모델"):
            self.orchestrator.restart_translation(job.id, model="unavailable-model")
        self.assertEqual(self.orchestrator.store.latest_translation_generation(job.id)["id"], previous["id"])
        restarted = self.orchestrator.restart_translation(job.id, model="model-b", upstream_provider="wafer")
        generation = self.orchestrator.store.latest_translation_generation(job.id)
        self.assertEqual(generation["supersedes_generation_id"], previous["id"])
        self.assertNotEqual(generation["config_hash"], previous["config_hash"])
        self.assertEqual(generation["model"], "model-b")
        self.assertEqual(generation["endpoint_key"], "external:openrouter")
        self.assertEqual(self.orchestrator.store.translation_items(generation["id"]), [])
        self.assertEqual(len(self.orchestrator.store.translation_items(previous["id"])), 241)
        for key in ("input_translation_generation_id", "comparison_translation_generation_id"):
            self.assertEqual(restarted.options[key], job.options[key])
        self.assertEqual(restarted.options["translation_prompt"], job.options["translation_prompt"])
        self.assertEqual(restarted.options["external_model"]["upstream_provider"], "wafer")
        self.assertEqual(restarted.options["external_model"]["model"], "model-b")
        self.assertIsNone(self.orchestrator.store.published_subtitle_generation(job.id))
        self.assertEqual(len(self.orchestrator.store.list_subtitle_generations(job.id)), 1)
        self.orchestrator.store.update(job.id, status="translation_running")
        with patch.object(RetryingJSONClient, "request", side_effect=self.echo_translation) as request:
            self.orchestrator._translate(self.orchestrator.store.get(job.id))
        self.assertEqual(request.call_count, 3)
        self.assertEqual(self.orchestrator.store.latest_translation_generation(job.id)["id"], generation["id"])
        self.assertEqual(len(self.orchestrator.store.translation_items(generation["id"])), 241)
        for call in request.call_args_list:
            self.assertEqual(call.kwargs["json"]["model"], "model-b")
            self.assertEqual(call.kwargs["json"]["provider"]["only"], ["wafer"])
            self.assertFalse(call.kwargs["json"]["provider"]["allow_fallbacks"])
            self.assertEqual(call.kwargs["json"]["session_id"], job.id)
        for event in self.orchestrator.store.events(job.id):
            if event.get("event_code") == "translation.completion.received":
                self.assertNotIn("test-secret", json.dumps(event))

    def test_restart_rejects_external_model_override_for_local_job(self) -> None:
        job = self.completed_source("local-restart-model")
        previous = self.orchestrator.store.latest_translation_generation(job.id)
        with self.assertRaisesRegex(ValueError, "외부 모델을 사용하는 작업"):
            self.orchestrator.restart_translation(job.id, model="model-b")
        with self.assertRaisesRegex(ValueError, "외부 모델을 사용하는 작업"):
            self.orchestrator.restart_translation(job.id, upstream_provider="wafer")
        self.assertEqual(self.orchestrator.store.get(job.id).options, job.options)
        self.assertEqual(self.orchestrator.store.latest_translation_generation(job.id)["id"], previous["id"])

    def test_external_review_has_separate_timing_including_historical_events(self) -> None:
        store = self.orchestrator.store
        for index, (operation, label) in enumerate((
            ("review_translate", "review"),
            ("external_review", "review"),
            ("external_review", "external_review"),
        )):
            job = store.create(
                job_id=str(index), source_rel=f"{index}.mkv", force_overwrite=False,
                operation=operation, options={},
            )
            store.add_event(
                job.id, "info", "timing", event_code="translation.pass.measured",
                phase="translation", payload={
                    "pass": label, "outcome": "completed", "active_seconds": 2,
                    "request_seconds": 3, "request_count": 1,
                    "media_duration_seconds": 850, "media_duration_bucket_minutes": 15,
                },
            )
        rows = store.media_duration_metrics()["translation_passes"]
        self.assertEqual({row["pass"]: row["sample_count"] for row in rows}, {
            "review": 1, "external_review": 2,
        })

    def test_external_stages_dispatch_concurrently_with_one_job_each(self) -> None:
        store = self.orchestrator.store
        self.orchestrator._set_translation_circuit("lost")
        for operation in ("draft_translate", "review_translate", "external_review"):
            for num in range(2):
                job_id = f"{operation}-{num}"
                store.create(
                    job_id=job_id, source_rel=f"{job_id}.mkv", force_overwrite=True,
                    operation=operation, options={"external_model": {
                        "provider": "venice" if num == 0 else "openrouter", "model": "model-a",
                    }},
                )
                store.update(job_id, status="transcribed")
        with patch.object(self.orchestrator._translation_executor, "submit", return_value=None):
            self.assertEqual(self.orchestrator._dispatch_translations(), 3)
            self.assertEqual(self.orchestrator._dispatch_translations(), 0)
            self.assertEqual(set(store.ids_with_status("translation_running")), {
                "draft_translate-0", "review_translate-0", "external_review-0",
            })
            store.update("review_translate-0", status="translated")
            self.assertEqual(self.orchestrator._dispatch_translations(), 1)
            self.assertEqual(store.get("review_translate-1").status, "translation_running")
            self.assertEqual(store.get("draft_translate-1").status, "transcribed")

    def test_openrouter_policy_is_pinned_for_both_passes_and_comparison(self) -> None:
        self.ready_profile("openrouter")
        store = self.orchestrator.store
        store.save_openrouter_routing(model="model-a", upstream_provider="host/fp8", zdr=True)
        sources = [
            self.completed_source("first", operation="transcribe"),
            self.completed_source("second"),
            self.completed_review("comparison"),
        ]
        jobs = [
            self.orchestrator.create_phase_translation_jobs(
                [source.id], stage=stage, prompt_category_id="jav",
                provider="openrouter", model="model-a",
            )[0]
            for stage, source in zip(("draft", "review"), sources[:2], strict=True)
        ]
        jobs.extend(self.orchestrator.create_external_review_jobs(
            [sources[2].id], provider="openrouter", model="model-a",
        ))
        author = self.orchestrator._external_generation_client(provider="openrouter", model="model-a")
        self.assertTrue(author.zdr)
        self.assertEqual(author.upstream_provider, "host/fp8")
        reviewer = self.orchestrator._external_generation_client(
            provider="openrouter", model="model-b", upstream_provider="other",
        )
        self.assertTrue(reviewer.zdr)
        self.assertEqual(reviewer.upstream_provider, "other")
        store.save_openrouter_routing(model="model-a", upstream_provider=None, zdr=False)
        for job in jobs:
            with self.subTest(operation=job.operation):
                self.assertTrue(job.options["external_model"]["zdr"])
                store.update(job.id, status="translation_running")
                with patch.object(RetryingJSONClient, "request", side_effect=self.echo_translation) as request:
                    self.orchestrator._translate(store.get(job.id))
                self.assertEqual(request.call_args.kwargs["json"]["provider"], {
                    "only": ["host/fp8"], "allow_fallbacks": False,
                    "require_parameters": True, "zdr": True,
                })

    def test_openrouter_policy_tightens_queued_jobs_without_changing_venice(self) -> None:
        for provider in ("openrouter", "venice"):
            self.ready_profile(provider)
            source = self.completed_source(provider, operation="transcribe")
            job = self.orchestrator.create_phase_translation_jobs(
                [source.id], stage="draft", prompt_category_id="jav", provider=provider, model="model-a",
            )[0]
            self.orchestrator.store.save_openrouter_routing(model="model-a", upstream_provider=None, zdr=True)
            self.orchestrator.store.update(job.id, status="translation_running")
            with patch.object(RetryingJSONClient, "request", side_effect=self.echo_translation) as request:
                self.orchestrator._translate(self.orchestrator.store.get(job.id))
            payload = request.call_args.kwargs["json"]
            if provider == "openrouter":
                self.assertEqual(payload["provider"], {"require_parameters": True, "zdr": True})
            else:
                self.assertNotIn("provider", payload)

    def test_external_dispatch_and_failure_leave_existing_local_queue_unchanged(self) -> None:
        store = self.orchestrator.store
        existing = []
        for status in ("translation_running", "transcribed"):
            job = store.create(
                job_id=status, source_rel=f"{status}.mkv", force_overwrite=False,
                operation="review_translate", options={"original": status},
            )
            store.update(job.id, status=status)
            existing.append(store.get(job.id))
        external = store.create(
            job_id="external", source_rel="external.mkv", force_overwrite=False,
            operation="external_review", options={"external_model": {
                "provider": "openrouter", "model": "model-a",
            }},
        )
        store.update(external.id, status="transcribed")
        self.orchestrator._set_translation_circuit("lost")
        with patch.object(self.orchestrator._translation_executor, "submit", return_value=None):
            self.assertEqual(self.orchestrator._dispatch_translations(), 1)
        self.assertEqual(store.get(external.id).phase, "external_review")
        self.assertIsNone(self.orchestrator._translation_assignment(external.id))
        self.orchestrator._set_translation_circuit("ready")
        self.orchestrator._run_stage(
            external.id, "external review", Mock(side_effect=ExternalServiceError("offline"))
        )
        self.assertEqual(store.get(external.id).status, "blocked")
        self.assertEqual(self.orchestrator.translation_circuit_state, "ready")
        for job in existing:
            self.assertEqual(store.get(job.id), job)

    def test_openrouter_recheck_and_store_reopen_preserve_models_and_queue(self) -> None:
        profile = self.orchestrator.update_external_model_profile(
            "openrouter", base_url="https://ignored.test", credential="test-secret",
            clear_credential=False, region="",
        )
        self.assertNotIn("test-secret", json.dumps(profile))
        self.assertEqual(profile["base_url"], "https://openrouter.ai/api/v1")
        with patch("stt_to_subtitle.orchestrator.list_external_models", return_value=["model-a"]):
            self.orchestrator.probe_external_model_profile("openrouter")
        self.orchestrator.select_external_model("openrouter", "model-a")
        queued = self.orchestrator.store.create(
            job_id="queued", source_rel="movie.mkv", force_overwrite=False,
            operation="review_translate", options={"original": "local"},
        )
        reopened = JobStore(self.orchestrator.store.database_path)
        self.assertEqual(reopened.get("queued"), queued)
        self.assertEqual(reopened.get_external_model_profile("openrouter")["selected_model"], "model-a")

    def test_external_review_does_not_consume_local_review_capacity(self) -> None:
        routing = self.orchestrator._translation_routing
        routing.stores["review"].update(
            "builtin", name="local", base_url="http://local.test/v1", token="",
            enabled=True, capacity=1,
        )
        routing.stores["review"].save_models("builtin", ["local-model"])
        self.orchestrator._refresh_translation_circuit_from_routing()
        for job_id, options in (
            ("external", {"external_model": {"provider": "openrouter", "model": "model-a"}}),
            ("second", {"external_model": {"provider": "venice", "model": "model-a"}}),
            ("local", {}),
        ):
            self.orchestrator.store.create(
                job_id=job_id, source_rel=f"{job_id}.mkv", force_overwrite=False,
                operation="external_review" if job_id == "external" else "review_translate",
                options=options,
            )
            self.orchestrator.store.update(job_id, status="transcribed")
        with patch.object(self.orchestrator._translation_executor, "submit", return_value=None):
            self.assertEqual(self.orchestrator._dispatch_translations(), 3)
        self.assertEqual(self.orchestrator.store.get("second").phase, "review_translation")
        self.assertIsNone(self.orchestrator._translation_assignment("second"))
        self.assertEqual(self.orchestrator.store.get("external").status, "translation_running")
        self.assertEqual(self.orchestrator.store.get("local").status, "translation_running")
        self.assertIsNone(self.orchestrator._translation_assignment("external"))
        self.assertEqual(self.orchestrator._translation_assignment("local")[0], "review")

    def test_external_first_pass_runs_without_local_route_and_keeps_failure_local(self) -> None:
        job = self.orchestrator.store.create(
            job_id="external-draft", source_rel="movie.mkv", force_overwrite=False,
            operation="draft_translate", options={"external_model": {
                "provider": "openrouter", "model": "model-a",
            }},
        )
        self.orchestrator.store.update(job.id, status="transcribed")
        self.orchestrator._set_translation_circuit("lost")
        with patch.object(self.orchestrator._translation_executor, "submit", return_value=None):
            self.assertEqual(self.orchestrator._dispatch_translations(), 1)
        self.assertEqual(self.orchestrator.store.get(job.id).phase, "draft_translation")
        self.assertIsNone(self.orchestrator._translation_assignment(job.id))
        self.orchestrator._set_translation_circuit("ready")
        self.orchestrator._run_stage(
            job.id, "translation", Mock(side_effect=ExternalServiceError("offline"))
        )
        failed = self.orchestrator.store.get(job.id)
        self.assertEqual(failed.status, "blocked")
        self.assertEqual(failed.reason_code, "draft_translation_unavailable")
        self.assertIn("1차 번역 외부 모델", failed.error)
        self.assertEqual(self.orchestrator.translation_circuit_state, "ready")

    def test_external_review_runs_without_local_route_and_keeps_failure_local(self) -> None:
        job = self.orchestrator.store.create(
            job_id="external-review", source_rel="movie.mkv", force_overwrite=False,
            operation="external_review", options={"external_model": {
                "provider": "openrouter", "model": "model-a",
            }},
        )
        self.orchestrator.store.update(job.id, status="transcribed")
        self.orchestrator._set_translation_circuit("lost")
        with patch.object(self.orchestrator._translation_executor, "submit", return_value=None):
            self.assertEqual(self.orchestrator._dispatch_translations(), 1)
        self.assertEqual(self.orchestrator.store.get(job.id).phase, "external_review")
        self.assertIsNone(self.orchestrator._translation_assignment(job.id))
        self.orchestrator._set_translation_circuit("ready")
        self.orchestrator._run_stage(
            job.id, "external review", Mock(side_effect=ExternalServiceError("offline"))
        )
        failed = self.orchestrator.store.get(job.id)
        self.assertEqual(failed.status, "blocked")
        self.assertEqual(failed.reason_code, "external_model_unavailable")
        self.assertIn("외부 검토 모델", failed.error)
        self.assertEqual(self.orchestrator.translation_circuit_state, "ready")


if __name__ == "__main__":
    unittest.main()
