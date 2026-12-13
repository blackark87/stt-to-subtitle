import copy
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
import wave
from unittest.mock import Mock, patch

from stt_to_subtitle.backend_config import BackendSettings
from stt_to_subtitle.contracts import add_segment_ids
from stt_to_subtitle.files import sha256_file, write_json_atomic
from stt_to_subtitle.job_store import JobStore
from stt_to_subtitle.orchestrator import SubtitleOrchestrator
from stt_to_subtitle.service_clients import ExternalStructuredCompletionClient
from stt_to_subtitle.transcript_review import (
    AUTOMATIC_REVIEW_OPTION, REVIEW_SYSTEM_PROMPT, TranscriptReviewValidationError,
    apply_proposals, review_batches, validate_proposals,
)
from stt_to_subtitle.transcript_review_tasks import TranscriptReviewTasks


def transcript(count=2):
    return {"schema_version": 1, "job_id": "synthetic-asr", "segments": add_segment_ids([
        {"start": index * 0.15, "end": index * 0.15 + 0.15,
         "text": "待っ" if index % 2 == 0 else "て", "speaker": "A",
         "word_ids": [f"word-{index}"]}
        for index in range(count)
    ])}


def proposal(ids=None, **overrides):
    return {"kind": "join", "source_ids": ids or ["segment-000001", "segment-000002"],
            "suggested_text": "待って", "suggested_speaker": "", "reason": "同じ単語の分割",
            **overrides}


class TranscriptReviewTests(unittest.TestCase):
    def test_detects_speaker_flip_and_zero_length_with_context(self):
        source = transcript(9)
        for index, segment in enumerate(source["segments"]):
            segment.update(start=index, end=index + 0.6, text="こんにちは")
        source["segments"][4].update(speaker="B", end=4)
        source["segments"][5].update(start=4.3, end=4.9)
        batches = review_batches(source)
        self.assertEqual(len(batches), 1)
        self.assertIn("zero_duration", batches[0]["issues"]["segment-000005"])
        self.assertIn("speaker_flip", batches[0]["issues"]["segment-000005"])
        self.assertEqual(len(batches[0]["target_segments"]), 5)
        self.assertEqual(len(batches[0]["reference_context"]), 4)

    def test_short_vocalization_is_not_automatically_flagged(self):
        source = transcript(1)
        source["segments"][0]["text"] = "あっ"
        self.assertEqual(review_batches(source), [])

    def test_batches_are_bounded_and_targets_never_repeat(self):
        batches = review_batches(transcript(253))
        self.assertEqual([len(batch["target_segments"]) for batch in batches], [120, 120, 13])
        ids = [s["id"] for batch in batches for s in batch["target_segments"]]
        self.assertEqual(len(set(ids)), 253)

    def test_safe_join_keeps_ids_lineage_words_and_original(self):
        source = transcript()
        original = copy.deepcopy(source)
        proposals = validate_proposals({"proposals": [proposal()]}, review_batches(source)[0], batch_index=0)
        self.assertFalse(proposals[0]["needs_audio"])
        result = apply_proposals(source, proposals, audio_confirmed=False)
        self.assertEqual(source, original)
        self.assertEqual(len(result["segments"]), 1)
        joined = result["segments"][0]
        self.assertEqual((joined["id"], joined["text"], joined["end"]), ("segment-000001", "待って", 0.3))
        self.assertEqual(joined["parent_span_ids"], ["segment-000001", "segment-000002"])
        self.assertEqual(joined["word_ids"], ["word-0", "word-1"])

    def test_only_overlapping_or_entirely_zero_length_joins_require_confirmation(self):
        for change in ({"start": 0.1},):
            with self.subTest(change=change):
                source = transcript()
                source["segments"][1].update(change)
                batch = {"target_segments": source["segments"], "reference_context": []}
                proposals = validate_proposals({"proposals": [proposal()]}, batch, batch_index=0)
                self.assertTrue(proposals[0]["needs_audio"])
                with self.assertRaisesRegex(ValueError, "음성 확인"):
                    apply_proposals(source, proposals, audio_confirmed=False)

    def test_split_word_with_different_speakers_merges_without_audio_and_removes_tail(self):
        source = transcript()
        source["segments"][0].update(id="1443", start=6088.558, end=6088.638, text="だ、")
        source["segments"][1].update(id="1444", start=6089.038, end=6089.118, text="め", speaker="B")
        batch = {"target_segments": source["segments"], "reference_context": []}
        proposals = validate_proposals({"proposals": [proposal(ids=["1443", "1444"], suggested_text="だめ", suggested_speaker="A")]}, batch, batch_index=0)
        self.assertFalse(proposals[0]["needs_audio"])
        result = apply_proposals(source, proposals, audio_confirmed=False)
        self.assertEqual(len(result["segments"]), 1)
        self.assertEqual(result["segments"][0]["id"], "1443")
        self.assertEqual(result["segments"][0]["text"], "だめ")
        self.assertEqual(result["segments"][0]["start"], 6088.558)
        self.assertEqual(result["segments"][0]["end"], 6089.118)
        self.assertNotIn("1444", [s["id"] for s in result["segments"]])

    def test_zero_length_fragment_can_join_neighbor_with_positive_span(self):
        source = transcript()
        source["segments"][0]["end"] = source["segments"][0]["start"]
        proposals = validate_proposals({"proposals": [proposal()]}, review_batches(source)[0], batch_index=0)
        self.assertFalse(proposals[0]["needs_audio"])
        self.assertEqual(len(apply_proposals(source, proposals, audio_confirmed=False)["segments"]), 1)

    def test_join_accepts_kana_kanji_and_recognition_corrections(self):
        for left, right, joined_text in (("たべ", "る", "食べる"), ("い", "た", "行った")):
            with self.subTest(joined_text=joined_text):
                source = transcript()
                source["segments"][0]["text"] = left
                source["segments"][1]["text"] = right
                original = copy.deepcopy(source)
                proposals = validate_proposals({"proposals": [proposal(suggested_text=joined_text)]},
                                               review_batches(source)[0], batch_index=0)
                result = apply_proposals(source, proposals, audio_confirmed=False)
                self.assertEqual(len(result["segments"]), 1)
                self.assertEqual(proposals[0]["suggested_text"], joined_text)
                self.assertEqual(result["segments"][0]["text"], joined_text)
                self.assertEqual(result["segments"][0]["id"], "segment-000001")
                self.assertEqual((result["segments"][0]["start"], result["segments"][0]["end"]), (0, 0.3))
                self.assertEqual(source, original)

    def test_empty_join_text_concatenates_source_without_changing_punctuation_or_spacing(self):
        for suggested_text in ("", " "):
            with self.subTest(suggested_text=suggested_text):
                source = transcript()
                source["segments"][0]["text"] = "だ、 "
                source["segments"][1]["text"] = " め…"
                original = copy.deepcopy(source)
                batch = {"target_segments": source["segments"], "reference_context": []}
                proposals = validate_proposals({"proposals": [proposal(suggested_text=suggested_text)]},
                                               batch, batch_index=0)
                result = apply_proposals(source, proposals, audio_confirmed=False)
                self.assertEqual(proposals[0]["suggested_text"], "だ、  め…")
                self.assertEqual(len(result["segments"]), 1)
                self.assertEqual(result["segments"][0]["text"], "だ、  め…")
                self.assertEqual(result["segments"][0]["id"], "segment-000001")
                self.assertEqual((result["segments"][0]["start"], result["segments"][0]["end"]), (0, 0.3))
                self.assertEqual(source, original)

    def test_applying_saved_join_keeps_nonempty_llm_text(self):
        source = transcript()
        proposals = validate_proposals({"proposals": [proposal()]}, review_batches(source)[0], batch_index=0)
        proposals[0]["suggested_text"] = "待ってください"
        result = apply_proposals(source, proposals, audio_confirmed=False)
        self.assertEqual(result["segments"][0]["text"], "待ってください")

    def test_all_supplied_segments_can_be_joined_across_input_fields(self):
        source = transcript(4)
        batch = {"target_segments": source["segments"][1:3],
                 "reference_context": [source["segments"][0], source["segments"][3]]}
        proposals = validate_proposals({"proposals": [
            proposal(ids=["segment-000001", "segment-000002"], suggested_text=""),
            proposal(ids=["segment-000003", "segment-000004"], suggested_text="待って"),
        ]}, batch, batch_index=0)
        result = apply_proposals(source, proposals, audio_confirmed=False)
        self.assertEqual([s["id"] for s in result["segments"]], ["segment-000001", "segment-000003"])
        self.assertEqual([s["text"] for s in result["segments"]], ["待って", "待って"])

    def test_all_supplied_segments_can_be_corrected_and_reason_ids_are_free_text(self):
        source = transcript(3)
        batch = {"target_segments": source["segments"][1:2],
                 "reference_context": [source["segments"][0], source["segments"][2]]}
        responses = [proposal(ids=[s["id"]], kind="text", suggested_text="修正",
                              reason="segment-000097의 문장을 근거로 수정")
                     for s in source["segments"]]
        proposals = validate_proposals({"proposals": responses}, batch, batch_index=0)
        result = apply_proposals(source, proposals, audio_confirmed=True)
        self.assertEqual([s["text"] for s in result["segments"]], ["修正"] * 3)
        self.assertTrue(all(p["source_ids"] == [s["id"]]
                            for p, s in zip(proposals, source["segments"])))

    def test_rejects_reordered_repeated_invented_and_single_segment_joins(self):
        source = transcript(3)
        batch = {"target_segments": source["segments"][:2], "reference_context": source["segments"][2:]}
        for proposals in ([proposal(ids=["segment-000002", "segment-000001"])],
                          [proposal(), proposal()],
                          [proposal(ids=["segment-000001", "segment-999999"])],
                          [proposal(ids=["segment-000001"])], [proposal(suggested_text=None)]):
            with self.subTest(proposals=proposals), self.assertRaises(ValueError):
                validate_proposals({"proposals": proposals}, batch, batch_index=0)

    def test_later_join_accepts_id_gap_left_by_an_earlier_merge(self):
        source = transcript(3)
        for segment, text in zip(source["segments"], ("たべ", "た", "い")):
            segment["text"] = text
        first = validate_proposals({"proposals": [proposal(suggested_text="食べた")]},
                                   review_batches(source)[0], batch_index=0)
        merged = apply_proposals(source, first, audio_confirmed=False)
        self.assertEqual([s["id"] for s in merged["segments"]], ["segment-000001", "segment-000003"])
        next_proposal = proposal(ids=["segment-000001", "segment-000003"], suggested_text="食べたい")
        batch = {"target_segments": merged["segments"], "reference_context": []}
        second = validate_proposals({"proposals": [next_proposal]}, batch, batch_index=0)
        result = apply_proposals(merged, second, audio_confirmed=False)
        self.assertEqual(len(result["segments"]), 1)
        self.assertEqual(result["segments"][0]["id"], "segment-000001")
        self.assertEqual(result["segments"][0]["text"], "食べたい")
        self.assertEqual(result["segments"][0]["end"], source["segments"][-1]["end"])

    def test_validation_error_identifies_unknown_duplicate_reused_and_reordered_ids(self):
        source = transcript(4)
        batch = review_batches(source)[0]
        cases = [
            ([proposal(ids=["segment-000001", "segment-999999"])], "unknown_ids", ["segment-999999"]),
            ([proposal(ids=["segment-000001", "segment-000001"])], "duplicate_ids", ["segment-000001"]),
            ([proposal(), proposal(ids=["segment-000002", "segment-000003"])], "previously_used_ids", ["segment-000002"]),
            ([proposal(ids=["segment-000002", "segment-000001"])], "positions", [1, 0]),
        ]
        for proposals, key, expected in cases:
            with self.subTest(key=key), self.assertRaises(TranscriptReviewValidationError) as raised:
                validate_proposals({"proposals": proposals}, batch, batch_index=0)
            details = raised.exception.details
            self.assertEqual(details[key], expected)
            self.assertEqual(details["proposal_number"], len(proposals))
            self.assertEqual(details["source_ids"], proposals[-1]["source_ids"])

    def test_text_needs_audio_but_speaker_is_automatic_and_timing_is_never_applied(self):
        source = transcript()
        batch = review_batches(source)[0]
        for kind, values in (("text", {"suggested_text": "まっ"}),
                             ("speaker", {"suggested_text": "", "suggested_speaker": "A"}),
                             ("timing", {"suggested_text": ""})):
            proposals = validate_proposals({"proposals": [proposal(
                ids=["segment-000001"], kind=kind, **values,
            )]}, batch, batch_index=0)
            if kind == "speaker":
                self.assertFalse(proposals[0]["needs_audio"])
                apply_proposals(source, proposals, audio_confirmed=False)
            else:
                self.assertTrue(proposals[0]["needs_audio"])
                with self.assertRaises(ValueError):
                    apply_proposals(source, proposals, audio_confirmed=False)
            if kind == "timing":
                with self.assertRaises(ValueError):
                    apply_proposals(source, proposals, audio_confirmed=True)

    def test_disconnected_timing_ids_are_split_with_original_times_and_unique_proposal_ids(self):
        source = transcript(3)
        source["segments"][2].update(start=88, end=88.32)
        original = copy.deepcopy(source)
        response = {"proposals": [
            proposal(ids=["segment-000001", "segment-000003"], kind="timing", suggested_text=""),
            proposal(ids=["segment-000002"], kind="text", suggested_text="訂正"),
        ]}
        raw = copy.deepcopy(response)
        batch = {"target_segments": source["segments"], "reference_context": []}
        proposals = validate_proposals(response, batch, batch_index=5)
        self.assertEqual(len(proposals), 3)
        self.assertEqual(len({p["id"] for p in proposals}), 3)
        for actual, expected in zip(proposals[:2], (source["segments"][0], source["segments"][2])):
            self.assertEqual(actual["source_ids"], [expected["id"]])
            self.assertEqual((actual["start"], actual["end"]), (expected["start"], expected["end"]))
            self.assertEqual(actual["source_text"], expected["text"])
            self.assertEqual(actual["source_speakers"], [expected["speaker"]])
            self.assertTrue(actual["needs_audio"])
            with self.assertRaises(ValueError):
                apply_proposals(source, [actual], audio_confirmed=True)
        self.assertEqual(source, original)
        self.assertEqual(response, raw)
        with self.assertRaisesRegex(ValueError, "연속"):
            validate_proposals({"proposals": [proposal(ids=["segment-000001", "segment-000003"])]},
                               batch, batch_index=5)

    def test_unchanged_source_echo_in_speaker_edit_is_harmless_but_real_text_change_rejected(self):
        source = transcript()
        source["segments"][1]["speaker"] = "B"
        batch = review_batches(source)[0]
        response = proposal(ids=["segment-000001"], kind="speaker", suggested_text="待っ", suggested_speaker="B")
        proposals = validate_proposals({"proposals": [response]}, batch, batch_index=0)
        self.assertEqual(proposals[0]["suggested_text"], "")
        updated = apply_proposals(source, proposals, audio_confirmed=False)
        self.assertEqual(updated["segments"][0]["text"], "待っ")
        self.assertEqual(updated["segments"][0]["speaker"], "B")
        with self.assertRaises(ValueError):
            validate_proposals({"proposals": [{**response, "suggested_text": "変えた"}]}, batch, batch_index=0)


class TranscriptReviewTaskTests(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.jobs = self.root / "jobs"
        self.store = JobStore(self.root / "jobs.sqlite3")
        self.source_path = self.root / "original.json"
        write_json_atomic(self.source_path, transcript())
        self.store.create(job_id="source", source_rel="fixture.mkv", force_overwrite=False,
                          operation="transcribe", options={}, status="transcription_completed")
        self.store.update("source", transcript_path=str(self.source_path))
        self.client = Mock()
        self.client.complete.return_value = {"proposals": [proposal()]}
        self.factory = Mock(return_value=self.client)
        self.create_audio = Mock()
        self.stop = threading.Event()
        self.tasks = TranscriptReviewTasks(jobs_dir=self.jobs, store=self.store,
            client_factory=self.factory, sanitize_error=lambda error: error.replace("secret", "[redacted]"),
            create_audio_job=self.create_audio, stop_event=self.stop)
        self.addCleanup(self.tasks.close)
        self.submit = patch.object(self.tasks.executor, "submit").start()
        self.addCleanup(patch.stopall)

    def create(self, **overrides):
        return self.tasks.create("source", provider="openrouter", model="deepseek/deepseek-v4.1-flash",
                                 upstream_provider="wafer/mxfp4", **overrides)

    def run_review(self, **overrides):
        report = self.create(**overrides)
        path = self.tasks._path("source", report["id"])
        self.tasks._run(path)
        return self.tasks.view("source", report["id"]), path

    def test_external_only_and_explicit_openrouter_pin_before_task_creation(self):
        for values in ({"provider": "ollama", "model": "local"},
                       {"provider": "openrouter", "model": "remote"},
                       {"provider": "venice", "model": "remote", "upstream_provider": "other"}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                self.tasks.create("source", **values)
        self.factory.assert_not_called()
        self.assertEqual(list(self.jobs.glob("*/transcript-reviews/*/review.json")), [])

    def test_checkpointed_resume_sends_same_guideline_and_only_remaining_batches(self):
        write_json_atomic(self.source_path, transcript(121))
        self.client.complete.side_effect = [{"proposals": []}, RuntimeError("secret unavailable")]
        report, path = self.run_review()
        self.assertEqual((report["status"], report["completed_batches"]), ("failed", 1))
        self.assertNotIn("secret", report["error"])
        self.assertEqual(self.source_path.read_bytes(), path.with_name("source.json").read_bytes())
        saved_logs = {p: p.read_bytes() for p in path.parent.glob("debug/*.json")}
        self.assertEqual(len(saved_logs), 2)
        self.client.complete.side_effect = None
        self.client.complete.return_value = {"proposals": []}
        self.tasks.resume("source", report["id"])
        self.tasks._run(path)
        self.assertEqual(self.client.complete.call_count, 3)
        requests = [call.args[0] for call in self.client.complete.call_args_list]
        self.assertTrue(all(request["messages"][0]["content"] == REVIEW_SYSTEM_PROMPT for request in requests))
        self.assertEqual(len(json.loads(requests[-1]["messages"][1]["content"])["target_segments"]), 1)
        self.assertEqual(self.tasks.view("source")["status"], "completed")
        self.assertEqual(self.store.get("source").transcript_path, str(self.source_path))
        self.assertEqual(len(list(path.parent.glob("debug/*.json"))), 3)
        for p, content in saved_logs.items():
            self.assertEqual(p.read_bytes(), content)

    def test_real_http_review_saves_raw_attempts_before_validation_and_omits_credentials(self):
        client = ExternalStructuredCompletionClient(
            provider="openrouter", base_url="https://openrouter.test/api/v1",
            credential="test-api-key-never-log", model="deepseek/deepseek-v4.1-flash",
            upstream_provider="wafer/mxfp4",
        )
        self.factory.return_value = client
        invalid = {"proposals": [proposal(ids=["segment-000001", "segment-999999"])]}
        results = [invalid, {"proposals": [proposal()]}]
        raw_bodies = [json.dumps({"provider": "Synthetic", "choices": [{"message": {
            "content": json.dumps(result, ensure_ascii=False, indent=2)}, "finish_reason": "stop"}]},
            ensure_ascii=False, indent=2) + "\n" for result in results]
        responses = [Mock(status_code=200, text=body) for body in raw_bodies]
        for response, body in zip(responses, raw_bodies):
            response.json.return_value = json.loads(body)
        observed_before_response = []

        def request(*args, **kwargs):
            logs = [json.loads(p.read_text()) for p in self.jobs.glob("*/transcript-reviews/*/debug/*.json")]
            current = next(record for record in logs if "finished_at" not in record)
            self.assertEqual(current["status"], "requesting")
            self.assertEqual(current["provider_request"], kwargs["json"])
            observed_before_response.append(current)
            return responses[len(observed_before_response) - 1]

        with patch.object(client, "request", side_effect=request):
            report, path = self.run_review()
        self.assertEqual(report["status"], "completed")
        logs = sorted([json.loads(p.read_text()) for p in path.parent.glob("debug/*.json")], key=lambda r: r["attempt"])
        self.assertEqual(len(logs), 2)
        self.assertEqual([r["status"] for r in logs], ["failed", "passed"])
        for index, record in enumerate(logs):
            self.assertEqual(record["raw_response"], raw_bodies[index])
            self.assertEqual(record["response"], results[index])
            self.assertEqual(record["http_status"], 200)
            self.assertEqual((record["job_id"], record["review_id"], record["batch_number"]), ("source", report["id"], 1))
            self.assertEqual(record["request"]["messages"][0]["content"], REVIEW_SYSTEM_PROMPT)
            self.assertEqual(record["provider_request"]["provider"]["only"], ["wafer/mxfp4"])
            self.assertNotIn("test-api-key-never-log", json.dumps(record))
            self.assertNotIn("Authorization", json.dumps(record))
            self.assertGreaterEqual(record["finished_at"], record["started_at"])
        self.assertEqual(logs[0]["validation_error"]["unknown_ids"], ["segment-999999"])
        self.assertEqual(logs[0]["validation_error"]["proposal_number"], 1)
        self.assertIn("TranscriptReviewValidationError", logs[0]["traceback"])
        self.assertEqual(logs[0]["failure_stage"], "validating")
        self.assertEqual((path.parent / "debug").stat().st_mode & 0o777, 0o700)
        self.assertIsNone(client.exchange_observer)
        self.assertNotIn("raw_response", report)

    def test_http_and_malformed_json_failures_keep_unparsed_response(self):
        for status, body in ((502, "raw upstream failure\n"), (200, "{invalid envelope\n"),
                             (200, '{"choices":[{"message":{"content":"{invalid output"}}]}')):
            with self.subTest(status=status, body=body):
                client = ExternalStructuredCompletionClient(
                    provider="openrouter", base_url="https://openrouter.test/api/v1",
                    credential="test-key", model="deepseek/deepseek-v4.1-flash",
                    upstream_provider="wafer/mxfp4",
                )
                self.factory.return_value = client
                response = Mock(status_code=status, text=body)
                try:
                    response.json.return_value = json.loads(body)
                except ValueError:
                    response.json.side_effect = ValueError("invalid JSON")
                with patch.object(client, "request", return_value=response) as request:
                    report, path = self.run_review()
                self.assertEqual(report["status"], "failed")
                self.assertEqual(report["completed_batches"], 0)
                request.assert_called_once()
                logs = [json.loads(p.read_text()) for p in path.parent.glob("debug/*.json")]
                self.assertEqual(len(logs), 1)
                self.assertEqual(logs[0]["raw_response"], body)
                self.assertEqual(logs[0]["http_status"], status)
                self.assertEqual(logs[0]["status"], "failed")
                self.assertEqual(logs[0]["failure_stage"], "requesting")
                self.assertIsNone(client.exchange_observer)
                response.close.assert_called_once()

    def test_auto_apply_preserves_original_and_records_new_revision(self):
        source = transcript()
        source["segments"][0]["text"] = "たべ"
        source["segments"][1]["text"] = "る"
        write_json_atomic(self.source_path, source)
        self.client.complete.return_value = {"proposals": [proposal(suggested_text="食べる")]}
        original_hash = sha256_file(self.source_path)
        report, _ = self.run_review(auto_apply_safe=True)
        self.assertEqual(report["applied_ids"], ["0-0"])
        self.assertFalse(report["stale"])
        current = self.store.get("source")
        self.assertNotEqual(current.transcript_path, str(self.source_path))
        self.assertEqual(current.status, "transcription_completed")
        self.assertEqual(sha256_file(self.source_path), original_hash)
        self.assertEqual(json.loads(Path(current.transcript_path).read_text())["segments"][0]["text"], "食べる")
        self.client.complete.assert_called_once()
        self.assertEqual(self.store.transcript_revisions("source")[0]["origin"], "automatic")
        with self.assertRaises(ValueError):
            self.tasks.apply("source", report["id"], proposal_ids=["0-0"], audio_confirmed=False)

    def test_empty_join_text_is_auto_applied_without_requesting_a_retry(self):
        self.client.complete.return_value = {"proposals": [proposal(suggested_text="")]}
        report, _ = self.run_review(auto_apply_safe=True)
        self.assertEqual(report["status"], "completed")
        self.assertEqual(report["applied_ids"], ["0-0"])
        segments = json.loads(Path(self.store.get("source").transcript_path).read_text())["segments"]
        self.assertEqual([(segment["id"], segment["text"]) for segment in segments], [("segment-000001", "待って")])
        self.client.complete.assert_called_once()
        self.create_audio.assert_not_called()

    def test_grouped_timing_is_split_without_retry_or_source_mutation(self):
        source = transcript(3)
        source["segments"][2].update(start=88, end=88.32)
        write_json_atomic(self.source_path, source)
        original_hash = sha256_file(self.source_path)
        response = {"proposals": [proposal(ids=["segment-000001", "segment-000003"],
                                            kind="timing", suggested_text="")]}
        self.client.complete.return_value = response
        report, path = self.run_review(auto_apply_safe=True)
        self.assertEqual((report["status"], report["completed_batches"]), ("completed", 1))
        self.assertEqual([p["source_ids"] for p in report["proposals"]],
                         [["segment-000001"], ["segment-000003"]])
        self.assertEqual(report["applied_ids"], [])
        self.assertEqual(sha256_file(self.source_path), original_hash)
        self.client.complete.assert_called_once()
        self.create_audio.assert_not_called()
        logs = [json.loads(p.read_text()) for p in path.parent.glob("debug/*.json")]
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["response"], response)
        self.assertEqual(logs[0]["status"], "passed")

    def test_invalid_response_is_corrected_once_without_advancing_checkpoint_early(self):
        invalid = {"proposals": [proposal(ids=["segment-000001", "segment-999999"])]}
        self.client.complete.side_effect = [invalid, {"proposals": [proposal()]}]
        report, _ = self.run_review(auto_apply_safe=True)
        self.assertEqual(report["status"], "completed")
        self.assertEqual(report["completed_batches"], 1)
        self.assertEqual(report["applied_ids"], ["0-0"])
        requests = [call.args[0] for call in self.client.complete.call_args_list]
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0]["messages"][0], requests[1]["messages"][0])
        feedback = json.loads(requests[1]["messages"][1]["content"])
        self.assertIn("validation_feedback", feedback)

    def test_repeated_invalid_response_stops_without_mutating_source(self):
        original_hash = sha256_file(self.source_path)
        self.client.complete.return_value = {"proposals": [proposal(ids=["segment-000001", "segment-999999"])]}
        report, _ = self.run_review(auto_apply_safe=True)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["completed_batches"], 0)
        self.assertEqual(self.client.complete.call_count, 2)
        self.assertEqual(sha256_file(self.source_path), original_hash)
        self.assertEqual(self.store.transcript_revisions("source"), [])

    def test_automatic_merge_and_speaker_correction_do_not_queue_audio(self):
        source = transcript(4)
        source["segments"][1]["speaker"] = "B"
        source["segments"][2]["speaker"] = "B"
        write_json_atomic(self.source_path, source)
        self.client.complete.return_value = {"proposals": [
            proposal(), proposal(ids=["segment-000003"], kind="speaker",
                                 suggested_text="", suggested_speaker="A"),
        ]}
        report, _ = self.run_review(auto_apply_safe=True)
        self.assertEqual(report["applied_ids"], ["0-0", "0-1"])
        current = json.loads(Path(self.store.get("source").transcript_path).read_text())
        self.assertEqual([s["id"] for s in current["segments"]], ["segment-000001", "segment-000003", "segment-000004"])
        self.assertEqual(current["segments"][1]["speaker"], "A")
        self.create_audio.assert_not_called()

    def test_settings_are_persistent_and_no_model_is_hardcoded(self):
        self.assertEqual(self.tasks.settings()["model"], "")
        self.assertFalse(self.tasks.settings()["enabled"])
        selection = {"enabled": True, "provider": "openrouter", "model": "custom/reviewer", "upstream_provider": "provider/fp8"}
        self.tasks.update_settings(**selection)
        self.assertEqual(json.loads(self.tasks.settings_path.read_text()), selection)
        self.assertEqual(self.tasks.settings(), selection)
        self.client.complete.assert_not_called()
        with self.assertRaises(ValueError):
            self.tasks.update_settings(**{**selection, "upstream_provider": None})
        self.assertEqual(self.tasks.settings(), selection)

    def test_marked_transcription_starts_automatically_once_and_resumes_after_restart(self):
        route = {"provider": "openrouter", "model": "custom/reviewer", "upstream_provider": "provider/fp8", "auto_apply_safe": True}
        self.store.update("source", options_json=json.dumps({AUTOMATIC_REVIEW_OPTION: route}))
        self.assertFalse(self.tasks.ready_for_translation(self.store.get("source")))
        self.tasks.ensure_automatic("source")
        report = self.tasks.view("source")
        self.assertTrue(report["automatic"])
        self.assertEqual(report["model"], "custom/reviewer")
        self.tasks.ensure_automatic("source")
        self.assertEqual(len(list(self.tasks._folder("source").glob("*/review.json"))), 1)
        self.tasks._submitted.clear()
        self.tasks.resume_pending(force=True)
        path = self.tasks._path("source", report["id"])
        self.assertIn(path, self.tasks._submitted)
        self.tasks._run(path)
        self.assertTrue(self.tasks.ready_for_translation(self.store.get("source")))
        with patch("stt_to_subtitle.transcript_review_tasks.review_batches") as prepare:
            self.tasks.ensure_automatic("source")
            prepare.assert_not_called()
        self.assertEqual(self.client.complete.call_count, 1)
        self.assertEqual(len(list(self.tasks._folder("source").glob("*/review.json"))), 1)

    def test_empty_automatic_review_does_not_require_external_access(self):
        clean = transcript(1)
        clean["segments"][0].update(end=1.5, text="こんにちは")
        write_json_atomic(self.source_path, clean)
        route = {"provider": "venice", "model": "reviewer", "auto_apply_safe": True}
        self.store.update("source", options_json=json.dumps({AUTOMATIC_REVIEW_OPTION: route}))
        self.tasks.ensure_automatic("source")
        report = self.tasks.view("source")
        self.assertEqual(report["total_batches"], 0)
        self.tasks._run(self.tasks._path("source", report["id"]))
        self.factory.assert_not_called()
        self.tasks.require_ready_for_translation(self.store.get("source"))

    def test_retired_settings_disable_new_reviews_without_rerouting_existing_jobs(self):
        route = {"provider": "retired", "model": "legacy", "auto_apply_safe": True}
        write_json_atomic(self.tasks.settings_path, {"enabled": True, **route})
        self.assertFalse(self.tasks.settings()["enabled"])
        self.store.update("source", options_json=json.dumps({AUTOMATIC_REVIEW_OPTION: route}))
        self.tasks.ensure_automatic("source")
        self.factory.assert_not_called()
        with self.assertRaisesRegex(ValueError, "지원하지 않습니다"):
            self.tasks.require_ready_for_translation(self.store.get("source"))
        report = self.tasks.create("source", provider="venice", model="reviewer")
        self.tasks._run(self.tasks._path("source", report["id"]))
        self.tasks.require_ready_for_translation(self.store.get("source"))

    def test_existing_transcription_is_not_backfilled_and_missing_credentials_stay_visible(self):
        self.tasks.resume_pending(force=True)
        self.assertIsNone(self.tasks.view("source"))
        route = {"provider": "openrouter", "model": "custom/reviewer", "upstream_provider": "provider/fp8", "auto_apply_safe": True}
        self.store.update("source", options_json=json.dumps({AUTOMATIC_REVIEW_OPTION: route}))
        self.factory.side_effect = ValueError("external credential unavailable")
        self.tasks.ensure_automatic("source")
        report = self.tasks.view("source")
        self.tasks._run(self.tasks._path("source", report["id"]))
        self.assertEqual(self.tasks.view("source")["status"], "failed")
        self.assertFalse(self.tasks.ready_for_translation(self.store.get("source")))
        self.assertEqual(self.store.get("source").transcript_path, str(self.source_path))
        self.client.complete.assert_not_called()

    def test_full_pipeline_waits_for_review_then_can_dispatch_translation(self):
        route = {"provider": "openrouter", "model": "custom/reviewer", "upstream_provider": "provider/fp8", "auto_apply_safe": True}
        self.store.update("source", operation="full", status="transcribed", options_json=json.dumps({AUTOMATIC_REVIEW_OPTION: route}))
        self.tasks.ensure_automatic("source")
        report = self.tasks.view("source")
        self.assertFalse(self.tasks.ready_for_translation(self.store.get("source")))
        self.tasks._run(self.tasks._path("source", report["id"]))
        self.assertEqual(self.tasks.view("source")["status"], "completed")
        self.assertEqual(self.store.get("source").status, "transcribed")
        self.assertTrue(self.tasks.ready_for_translation(self.store.get("source")))

    def test_restart_after_last_batch_before_auto_apply_uses_saved_proposals(self):
        report, path = self.run_review()
        saved = self.tasks._read(path)
        saved["auto_apply_safe"] = True
        write_json_atomic(path, saved)
        self.factory.side_effect = AssertionError("No inference is needed for saved corrections")
        self.tasks._run(path)
        self.assertEqual(self.client.complete.call_count, 1)
        self.assertEqual(self.tasks.view("source")["applied_ids"], ["0-0"])

    def test_revision_compare_and_swap_prevents_concurrent_overwrite(self):
        report, _ = self.run_review()
        original = self.store.record_transcript_revision

        def concurrent_change(**kwargs):
            self.store.update("source", transcript_path="other-revision.json")
            return original(**kwargs)

        with patch.object(self.store, "record_transcript_revision", side_effect=concurrent_change):
            with self.assertRaisesRegex(ValueError, "변경"):
                self.tasks.apply("source", report["id"], proposal_ids=["0-0"], audio_confirmed=False)
        self.assertEqual(self.store.transcript_revisions("source"), [])
        self.assertEqual(self.store.get("source").transcript_path, "other-revision.json")

    def test_stale_review_cannot_replace_current_transcript(self):
        report, _ = self.run_review()
        write_json_atomic(self.source_path, transcript(3))
        self.assertTrue(self.tasks.view("source")["stale"])
        with self.assertRaisesRegex(ValueError, "변경"):
            self.tasks.apply("source", report["id"], proposal_ids=["0-0"], audio_confirmed=True)
        self.assertEqual(self.store.transcript_revisions("source"), [])

    def test_audio_followup_is_separate_and_new_speaker_ids_remain_unverified(self):
        source = transcript()
        source["segments"][1]["speaker"] = "B"
        write_json_atomic(self.source_path, source)
        report, path = self.run_review(auto_apply_safe=False)
        self.assertEqual(report["applied_ids"], [])
        audio_path = self.root / "audio-transcript.json"
        write_json_atomic(audio_path, transcript())
        self.store.create(job_id="audio", source_rel="fixture.mkv", force_overwrite=False,
                          operation="transcribe", options={"transcript_review_audio": {}},
                          status="audio_ready")
        self.create_audio.return_value = self.store.get("audio")
        self.tasks.queue_audio("source", report["id"], "0-0")
        self.tasks._run(path)
        self.assertEqual(self.tasks.view("source")["status"], "waiting_audio")
        self.store.update("audio", status="transcription_completed", transcript_path=str(audio_path))
        self.tasks._run(path)
        result = self.tasks.view("source")
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["audio_jobs"][0]["status"], "reviewed")
        self.assertEqual(result["proposals"][0]["audio_job_id"], "audio")
        self.assertFalse(result["proposals"][0]["needs_audio"])
        request = json.loads(self.client.complete.call_args.args[0]["messages"][1]["content"])
        self.assertIn("do not equate", request["audio_evidence"]["note"])
        self.assertEqual(self.store.get("source").transcript_path, str(self.source_path))
        logs = [json.loads(p.read_text()) for p in path.parent.glob("debug/*.json")]
        audio_log = next(record for record in logs if record["purpose"] == "audio_review")
        self.assertEqual(audio_log["status"], "passed")
        self.assertIn("audio_evidence", json.loads(audio_log["request"]["messages"][1]["content"]))

    def test_scheduler_skips_corrupt_report_and_resumes_pending(self):
        report = self.create()
        bad = self.jobs / "broken" / "transcript-reviews" / "bad" / "review.json"
        bad.parent.mkdir(parents=True)
        bad.write_text("not-json")
        self.tasks._submitted.clear()
        with self.assertLogs("stt_to_subtitle.transcript_review_tasks", level="WARNING"):
            self.tasks.resume_pending(force=True)
        self.assertIn(self.tasks._path("source", report["id"]), self.tasks._submitted)


class TranscriptReviewPriorityTests(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root / "media").mkdir()
        self.orchestrator = SubtitleOrchestrator(BackendSettings(
            state_dir=self.root / "state", media_root=self.root / "media",
            stt_base_url="http://stt.test", stt_token=""))
        self.addCleanup(self.orchestrator.stop)
        self.store = self.orchestrator.store
        self.orchestrator._stt_executor.submit = Mock()
        self.orchestrator._set_runtime_health("builtin", "ready", readiness={
            "status": "ready", "backends": {"hybrid": {"status": "ready"}}})

    def add_job(self, job_id, status="audio_ready", urgent=False, backend="hybrid"):
        return self.store.create(job_id=job_id, source_rel=f"{job_id}.mkv", force_overwrite=False,
            operation="transcribe", status=status, options={"backend": backend,
            **({"transcript_review_audio": {"source_job_id": "original"}} if urgent else {})})

    def test_cleanup_keeps_review_checkpoints_for_existing_transcripts(self):
        self.add_job("source", status="transcription_completed")
        root = self.orchestrator.settings.jobs_dir
        source = root / "source" / "transcript.json"
        write_json_atomic(source, transcript())
        self.store.update("source", transcript_path=str(source))
        review = root / "source" / "transcript-reviews" / ("a" * 32)
        keep = [review / "review.json", review / "source.json", review / "debug" / "batch.json"]
        orphan = root / "removed" / "transcript-reviews" / ("b" * 32) / "review.json"
        for path in [*keep, orphan]:
            write_json_atomic(path, {})
            os.utime(path, (1, 1))
        audit = self.orchestrator.artifact_audit()
        self.assertEqual(audit["cleanup_eligible_count"], 1)
        self.orchestrator.cleanup_artifacts(expected_token=audit["cleanup_token"])
        self.assertFalse(orphan.exists())
        self.assertTrue(all(path.is_file() for path in keep))

    def test_late_audio_review_precedes_twenty_waiting_jobs(self):
        for index in range(20):
            self.add_job(f"normal-{index:02d}")
        urgent = self.add_job("urgent", urgent=True)
        self.assertEqual(self.store.dispatchable_ids_with_status("audio_ready")[0], urgent.id)
        self.assertEqual(self.orchestrator._dispatch_transcriptions(), 1)
        self.assertEqual(self.store.get(urgent.id).status, "transcription_running")
        self.assertTrue(all(self.store.get(f"normal-{index:02d}").status == "audio_ready" for index in range(20)))
        self.add_job("extraction-normal", status="queued")
        self.add_job("extraction-urgent", status="queued", urgent=True)
        self.assertEqual(self.store.dispatchable_ids_with_status("queued")[0], "extraction-urgent")

    def test_actual_transcription_completion_triggers_configured_model_and_merges_tail(self):
        (self.root / "media" / "fixture.mkv").touch()
        tasks = self.orchestrator.transcript_reviews
        client = Mock()
        client.complete.return_value = {"proposals": [proposal()]}
        with patch.object(tasks, "client_factory", return_value=client), patch.object(tasks.executor, "submit"):
            tasks.update_settings(enabled=True, provider="openrouter", model="config/reviewer", upstream_provider="provider/fp8")
            job = self.orchestrator.create_job("fixture.mkv", force_overwrite=False, operation="transcribe", options={})
            self.assertEqual(job.options[AUTOMATIC_REVIEW_OPTION]["model"], "config/reviewer")
            tasks.update_settings(enabled=False, provider="openrouter", model="other/model", upstream_provider="provider/other")
            audio = self.root / "fixture.wav"
            with wave.open(str(audio), "wb") as stream:
                stream.setnchannels(1)
                stream.setsampwidth(2)
                stream.setframerate(16000)
                stream.writeframes(b"\0\0" * 16000)
            self.store.update(job.id, status="transcription_running", audio_path=str(audio), audio_sha256=sha256_file(audio))
            with patch.object(self.orchestrator.stt_client, "transcribe", return_value=transcript()):
                self.orchestrator._transcribe(self.store.get(job.id))
            report = tasks.view(job.id)
            self.assertTrue(report["automatic"])
            self.assertEqual(report["model"], "config/reviewer")
            tasks._run(tasks._path(job.id, report["id"]))
        self.assertEqual(tasks.view(job.id)["applied_ids"], ["0-0"])
        current = self.store.get(job.id)
        self.assertEqual(len(json.loads(Path(current.transcript_path).read_text())["segments"]), 1)
        self.assertEqual(len(self.store.transcript_revisions(job.id)), 2)
        self.assertTrue(tasks.ready_for_translation(current))

    def test_translation_dispatch_waits_for_automatic_review_completion(self):
        route = {"provider": "openrouter", "model": "custom/reviewer", "upstream_provider": "provider/fp8", "auto_apply_safe": True}
        path = self.root / "original.json"
        write_json_atomic(path, transcript())
        self.store.create(job_id="waiting", source_rel="fixture.mkv", force_overwrite=False, operation="full",
            status="transcribed", options={AUTOMATIC_REVIEW_OPTION: route})
        self.store.update("waiting", transcript_path=str(path))
        executor = Mock()
        self.assertFalse(self.orchestrator._dispatch_one("transcribed", "translation_running", "translation", executor, Mock()))
        client = Mock()
        client.complete.return_value = {"proposals": [proposal()]}
        tasks = self.orchestrator.transcript_reviews
        with patch.object(tasks, "client_factory", return_value=client), patch.object(tasks.executor, "submit"):
            tasks.ensure_automatic("waiting")
            report = tasks.view("waiting")
            tasks._run(tasks._path("waiting", report["id"]))
        self.assertTrue(self.orchestrator._dispatch_one("transcribed", "translation_running", "translation", executor, Mock()))
        self.assertEqual(self.store.get("waiting").status, "translation_running")
        executor.submit.assert_called_once()

    def test_reserves_next_slot_while_urgent_clip_extracts_and_respects_backend(self):
        self.add_job("normal")
        self.add_job("urgent", status="extracting", urgent=True)
        self.assertEqual(self.orchestrator._dispatch_transcriptions(), 0)
        self.store.update("urgent", status="audio_ready")
        self.assertEqual(self.orchestrator._dispatch_transcriptions(), 1)
        self.assertEqual(self.store.get("normal").status, "audio_ready")

    def test_incompatible_urgent_request_does_not_block_other_backend(self):
        self.add_job("normal")
        self.add_job("urgent", status="queued", urgent=True, backend="whisperjav")
        self.assertEqual(self.orchestrator._dispatch_transcriptions(), 1)
        self.assertEqual(self.store.get("normal").status, "transcription_running")

    def test_current_running_transcription_is_not_interrupted(self):
        self.add_job("running")
        self.assertEqual(self.orchestrator._dispatch_transcriptions(), 1)
        self.add_job("urgent", urgent=True)
        self.assertEqual(self.orchestrator._dispatch_transcriptions(), 0)
        self.assertEqual(self.store.get("running").status, "transcription_running")
        self.assertEqual(self.store.get("urgent").status, "audio_ready")

    def test_other_free_runtime_slot_can_dispatch_normal_after_priority_claim(self):
        self.add_job("normal")
        self.add_job("urgent", urgent=True)
        endpoint = self.store.create_runtime_endpoint(name="second", base_url="http://second.test", token="", enabled=True, capacity=1)
        self.orchestrator._install_runtime_endpoint(endpoint)
        self.orchestrator._set_runtime_health(endpoint.id, "ready", readiness={"status": "ready"})
        self.assertEqual(self.orchestrator._dispatch_transcriptions(), 2)
        self.assertEqual(self.store.get("normal").status, "transcription_running")

    def test_clip_creation_preserves_source_job_and_registers_priority(self):
        source_file = self.root / "media" / "source.mkv"
        source_file.touch()
        source = self.store.create(job_id="source", source_rel="source.mkv", force_overwrite=False,
            operation="transcribe", status="transcription_completed", options={"backend": "hybrid"})
        before = self.store.get(source.id)
        audio = self.orchestrator._create_transcript_review_audio_job(
            source, review_id="r", proposal={"id": "p", "start": 10, "end": 11})
        self.assertEqual(self.store.get(source.id), before)
        self.assertEqual(audio.options["start_seconds"], 8.5)
        self.assertEqual(audio.options["duration_seconds"], 4.0)
        self.assertEqual(self.store.dispatchable_ids_with_status("queued"), [audio.id])
        again = self.orchestrator._create_transcript_review_audio_job(
            source, review_id="r", proposal={"id": "p", "start": 10, "end": 11})
        self.assertEqual(again.id, audio.id)
        with self.assertRaises(ValueError):
            self.orchestrator._create_transcript_review_audio_job(
                source, review_id="r", proposal={"id": "too-long", "start": 10, "end": 80})

    def test_auxiliary_clip_is_not_latest_media_transcript_or_audio(self):
        self.add_job("full", status="transcription_completed")
        self.store.update("full", transcript_path="full.json", audio_path="full.wav")
        self.store.create(job_id="clip", source_rel="full.mkv", force_overwrite=False,
            operation="transcribe", options={"transcript_review_audio": {}},
            status="transcription_completed")
        self.store.update("clip", transcript_path="clip.json", audio_path="clip.wav")
        self.assertEqual(self.store.latest_transcript_job("full.mkv").id, "full")
        self.assertEqual(self.store.latest_transcription_jobs_by_source()["full.mkv"].id, "full")
        self.store.update("full", status="audio_completed")
        self.store.update("clip", status="audio_completed")
        self.assertEqual(self.store.latest_audio_job("full.mkv").id, "full")

    def test_corrected_revision_can_translate_without_changing_prior_draft_input(self):
        source_path = self.root / "source.json"
        write_json_atomic(source_path, transcript())
        self.add_job("source", status="transcription_completed")
        self.store.update("source", transcript_path=str(source_path))
        self.store.save_external_model_profile(
            provider="openrouter", base_url="https://openrouter.ai/api/v1", credential="test-key",
            region="", selected_model="test/model", models=["test/model"], status="ready")
        local = self.orchestrator._translation_routing.stores["draft"]
        local.update("builtin", name="local", base_url="http://draft.test/v1", token="", enabled=True, capacity=1)
        local.save_models("builtin", ["draft-model"])

        def draft():
            return self.orchestrator.create_phase_translation_jobs(
                ["source"], prompt_category_id="jav", stage="draft")[0]

        before = draft()
        before_hash = sha256_file(Path(before.transcript_path))
        with self.assertRaisesRegex(ValueError, "동일한 입력"):
            draft()
        client = Mock()
        client.complete.return_value = {"proposals": [proposal()]}
        tasks = self.orchestrator.transcript_reviews
        with patch.object(tasks, "client_factory", return_value=client), patch.object(tasks.executor, "submit"):
            review = tasks.create("source", provider="openrouter", model="test/model",
                upstream_provider="wafer/mxfp4", auto_apply_safe=True)
            tasks._run(tasks._path("source", review["id"]))
        after = draft()
        self.assertNotEqual(before.id, after.id)
        self.assertEqual(sha256_file(Path(before.transcript_path)), before_hash)
        self.assertEqual(len(json.loads(Path(after.transcript_path).read_text())["segments"]), 1)
        self.assertEqual(after.options["input_transcript_revision_id"], self.store.get("source").transcript_revision_id)


class TranscriptReviewApiTests(unittest.TestCase):
    def test_transcript_review_provider_is_independent_of_selected_translation_model(self):
        from fastapi.testclient import TestClient
        from stt_to_subtitle.backend_api import create_backend_app

        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "media").mkdir()
            settings = BackendSettings(state_dir=root / "state", media_root=root / "media", stt_base_url="", stt_token="")
            with TestClient(create_backend_app(settings)) as client:
                client.app.state.orchestrator.stop()
                with patch("stt_to_subtitle.backend_settings_api.service_from_request") as services:
                    configuration = {"enabled": True, "provider": "openrouter", "model": "test/reviewer", "upstream_provider": "provider/fp8"}
                    services.return_value.transcript_reviews.update_settings.return_value = configuration
                    self.assertEqual(client.put("/api/v1/settings/transcript-review", json=configuration).status_code, 200)
                    services.return_value.transcript_reviews.update_settings.assert_called_once_with(**configuration)
                    self.assertEqual(client.put("/api/v1/settings/transcript-review", json={**configuration, "provider": "ollama"}).status_code, 422)
                with patch("stt_to_subtitle.backend_jobs_api.service_from_request") as services:
                    services.return_value.create_phase_translation_jobs.return_value = []
                    selection = {"job_ids": ["source"], "prompt_category_id": "jav", "provider": "openrouter", "model": "test/translator", "upstream_provider": "provider/fp4"}
                    self.assertEqual(client.post("/api/v1/jobs/actions/draft-translate", json=selection).status_code, 201)
                    services.return_value.create_phase_translation_jobs.assert_called_once_with(
                        ["source"], prompt_category_id="jav", provider="openrouter",
                        model="test/translator", upstream_provider="provider/fp4", stage="draft",
                    )

    def test_review_routes_validate_external_selection_and_do_not_infer_on_get(self):
        from fastapi.testclient import TestClient
        from stt_to_subtitle.backend_api import create_backend_app

        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "media").mkdir()
            settings = BackendSettings(state_dir=root / "state", media_root=root / "media", stt_base_url="", stt_token="")
            with TestClient(create_backend_app(settings)) as client:
                client.app.state.orchestrator.stop()
                with patch("stt_to_subtitle.backend_jobs_api.service_from_request") as service_from_request:
                    service = service_from_request.return_value
                    service.transcript_reviews.view.return_value = None
                    response = client.get("/api/v1/jobs/source/transcript-reviews/latest")
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json(), {"review": None})
                    service.transcript_reviews.create.assert_not_called()
                    for payload in ({"provider": "ollama", "model": "local"},
                                    {"provider": "openrouter", "model": ""}):
                        self.assertEqual(client.post("/api/v1/jobs/source/transcript-reviews", json=payload).status_code, 422)
                    service.transcript_reviews.create.return_value = {"id": "review"}
                    selection = {"provider": "openrouter", "model": "deepseek/deepseek-v4.1-flash",
                                 "upstream_provider": "wafer/mxfp4", "auto_apply_safe": True}
                    response = client.post("/api/v1/jobs/source/transcript-reviews", json=selection)
                    self.assertEqual(response.status_code, 202)
                    service.transcript_reviews.create.assert_called_once_with("source", **selection)
                    service.transcript_reviews.apply.return_value = {"id": "review"}
                    response = client.post("/api/v1/jobs/source/transcript-reviews/review/apply", json={"proposal_ids": ["p"]})
                    self.assertEqual(response.status_code, 200)
                    service.transcript_reviews.apply.assert_called_once_with("source", "review", proposal_ids=["p"], audio_confirmed=False)
                    service.transcript_reviews.queue_audio.return_value = {"id": "review"}
                    response = client.post("/api/v1/jobs/source/transcript-reviews/review/audio", json={"proposal_id": "p"})
                    self.assertEqual(response.status_code, 202)
                    service.transcript_reviews.queue_audio.assert_called_once_with("source", "review", "p")


if __name__ == "__main__":
    unittest.main()
