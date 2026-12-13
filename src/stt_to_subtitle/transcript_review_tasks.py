"""Checkpointed external transcript review and priority audio follow-up."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import logging
from pathlib import Path
import re
import threading
import time
import traceback
from typing import Any, Callable, Mapping
from uuid import uuid4

from .artifacts import artifact_filename
from .contracts import validate_transcript
from .external_models import EXTERNAL_MODEL_DEFAULT_URLS
from .files import exclusive_file_lock, sha256_file, write_json_atomic
from .job_store import JobStore, PipelineJob
from .service_clients import ExternalStructuredCompletionClient
from .transcript_review import (
    AUTOMATIC_REVIEW_OPTION, DEFAULT_REVIEW_SETTINGS, REVIEW_SYSTEM_PROMPT, REVIEW_VERSION, apply_proposals,
    review_batches, review_request, validate_proposals,
)

logger = logging.getLogger(__name__)


class TranscriptReviewTasks:
    def __init__(
        self, *, jobs_dir: Path, store: JobStore,
        client_factory: Callable[..., Any], sanitize_error: Callable[[str], str],
        create_audio_job: Callable[..., PipelineJob], stop_event: threading.Event,
        settings_path: Path | None = None,
    ) -> None:
        self.jobs_dir = jobs_dir
        self.store = store
        self.client_factory = client_factory
        self.sanitize_error = sanitize_error
        self.create_audio_job = create_audio_job
        self.stop_event = stop_event
        self.settings_path = settings_path or jobs_dir.parent / "transcript-review-settings.json"
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="transcript-review")
        self._submitted: set[Path] = set()
        self._lock = threading.Lock()
        self._poll_after = 0.0

    def close(self) -> None:
        self.executor.shutdown(wait=False, cancel_futures=True)

    def settings(self) -> dict[str, Any]:
        saved = self._read(self.settings_path) if self.settings_path.is_file() else {}
        if saved.get("provider") not in EXTERNAL_MODEL_DEFAULT_URLS:
            return dict(DEFAULT_REVIEW_SETTINGS)
        return {**DEFAULT_REVIEW_SETTINGS, **saved}

    def update_settings(
        self, *, enabled: bool, provider: str, model: str, upstream_provider: str | None,
    ) -> dict[str, Any]:
        selection = {"provider": provider, "model": model.strip(), "upstream_provider": upstream_provider}
        if enabled:
            self._validate_selection(**selection)
            self.client_factory(**selection)
        settings = {"enabled": enabled, **selection}
        write_json_atomic(self.settings_path, settings)
        return settings

    @staticmethod
    def _validate_selection(*, provider: str, model: str, upstream_provider: str | None) -> None:
        if provider not in EXTERNAL_MODEL_DEFAULT_URLS:
            raise ValueError("전사 검토에는 외부 LLM만 사용할 수 있습니다.")
        if not model.strip():
            raise ValueError("전사 검토에 사용할 외부 모델을 선택하세요.")
        if provider == "openrouter" and not upstream_provider:
            raise ValueError("OpenRouter에서 고정할 추론 제공자 slug를 입력하세요.")
        if upstream_provider and (
            provider != "openrouter" or not re.fullmatch(r"[a-z0-9][a-z0-9._/-]{0,127}", upstream_provider)
        ):
            raise ValueError("OpenRouter 추론 제공자 slug가 올바르지 않습니다.")

    def _job(self, job_id: str) -> PipelineJob:
        job = self.store.get(job_id)
        if job is None:
            raise ValueError("job not found")
        eligible = (job.operation == "transcribe" and job.status == "transcription_completed") or (
            job.operation == "full" and job.status in {"transcribed", "translation_paused"}
        )
        if (not eligible
                or isinstance(job.options.get("transcript_review_audio"), dict)):
            raise ValueError("완료된 전사 작업에서 외부 전사 검토를 실행하세요.")
        if not job.transcript_path or not Path(job.transcript_path).is_file():
            raise ValueError("전사 파일이 없습니다.")
        return job

    def _folder(self, job_id: str) -> Path:
        if self.store.get(job_id) is None:
            raise ValueError("job not found")
        folder = (self.jobs_dir / job_id / "transcript-reviews").resolve()
        folder.relative_to(self.jobs_dir.resolve())
        return folder

    def _path(self, job_id: str, review_id: str) -> Path:
        if not re.fullmatch(r"[a-f0-9]{32}", review_id):
            raise ValueError("전사 검토 ID가 올바르지 않습니다.")
        return self._folder(job_id) / review_id / "review.json"

    @staticmethod
    def _read(path: Path) -> dict[str, Any]:
        if not path.is_file():
            raise ValueError("전사 검토 결과를 찾을 수 없습니다.")
        report = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(report, dict):
            raise ValueError("전사 검토 파일 형식이 올바르지 않습니다.")
        return report

    def view(self, job_id: str, review_id: str | None = None) -> dict[str, Any] | None:
        if review_id is None:
            paths = list(self._folder(job_id).glob("*/review.json"))
            if not paths:
                return None
            path = max(paths, key=lambda candidate: self._read(candidate)["created_at"])
        else:
            path = self._path(job_id, review_id)
        report = self._read(path)
        job = self.store.get(job_id)
        stale = not job or job.transcript_path != report["working_path"]
        if not stale:
            stale = not Path(job.transcript_path).is_file() or (
                sha256_file(Path(job.transcript_path)) != report["working_hash"]
            )
        keys = (
            "id", "job_id", "provider", "model", "upstream_provider", "status",
            "created_at", "updated_at", "error", "proposals", "applied_ids", "audio_jobs",
            "completed_batches", "instruction_version",
        )
        return {
            **{key: report[key] for key in keys},
            "total_batches": len(report["batches"]),
            "candidate_segments": sum(len(batch["issues"]) for batch in report["batches"]),
            "stale": stale,
            "auto_apply_safe": report.get("auto_apply_safe", False),
            "automatic": report.get("automatic", False),
        }

    def create(
        self, job_id: str, *, provider: str, model: str,
        upstream_provider: str | None = None,
        auto_apply_safe: bool = False,
        automatic: bool = False,
    ) -> dict[str, Any]:
        job = self._job(job_id)
        self._validate_selection(provider=provider, model=model, upstream_provider=upstream_provider)
        # Validate the selected external route before creating any task artifact.
        if not automatic:
            self.client_factory(provider=provider, model=model, upstream_provider=upstream_provider)
        folder = self._folder(job_id)
        with exclusive_file_lock(folder / ".create.lock"):
            latest = self.view(job_id)
            if automatic and latest is not None and not latest["stale"]:
                return latest
            if any(
                self._read(candidate)["status"] in {"queued", "running", "waiting_audio"}
                for candidate in folder.glob("*/review.json")
            ):
                raise ValueError("이미 실행 중인 전사 검토가 있습니다.")
            # The scheduler revisits completed jobs. Only prepare new review inputs once.
            source = json.loads(Path(job.transcript_path).read_text(encoding="utf-8"))
            batches = review_batches(source)
            review_id = uuid4().hex
            path = self._path(job_id, review_id)
            now = time.time()
            report = {
                "id": review_id, "job_id": job_id, "provider": provider,
                "model": model.strip(), "upstream_provider": upstream_provider,
                "status": "queued", "created_at": now, "updated_at": now,
                "working_path": job.transcript_path,
                "working_hash": sha256_file(Path(job.transcript_path)),
                "source_revision_id": job.transcript_revision_id,
                "instruction_version": REVIEW_VERSION, "system_prompt": REVIEW_SYSTEM_PROMPT,
                "batches": batches, "completed_batches": 0, "proposals": [],
                "applied_ids": [], "audio_jobs": [], "error": None,
                "auto_apply_safe": auto_apply_safe,
                "automatic": automatic,
            }
            write_json_atomic(path.with_name("source.json"), source)
            write_json_atomic(path, report)
            self._submit(path)
        return self.view(job_id, review_id)  # type: ignore[return-value]

    def _submit(self, path: Path) -> None:
        with self._lock:
            if path in self._submitted or self.stop_event.is_set():
                return
            self._submitted.add(path)
        future = self.executor.submit(self._run, path)
        future.add_done_callback(lambda _future: self._forget(path))

    def _forget(self, path: Path) -> None:
        with self._lock:
            self._submitted.discard(path)

    def resume_pending(self, *, force: bool = False) -> None:
        if not force and time.monotonic() < self._poll_after:
            return
        self._poll_after = time.monotonic() + 5
        for status in ("transcription_completed", "transcribed", "translation_paused"):
            for job_id in self.store.ids_with_status(status):
                self.ensure_automatic(job_id)
        for path in self.jobs_dir.glob("*/transcript-reviews/*/review.json"):
            try:
                report = self._read(path)
                if report["status"] in {"queued", "running", "waiting_audio"} or self._needs_safe_apply(report):
                    self._submit(path)
            except (OSError, ValueError, KeyError):
                logger.warning("Skipping unreadable transcript review: %s", path)

    def ensure_automatic(self, job_id: str) -> None:
        job = self.store.get(job_id)
        if job is None or job.job_stop_requested or isinstance(job.options.get("transcript_review_audio"), dict):
            return
        selection = job.options.get(AUTOMATIC_REVIEW_OPTION)
        if not isinstance(selection, dict) or job.operation not in {"transcribe", "full"}:
            return
        if selection.get("provider") not in EXTERNAL_MODEL_DEFAULT_URLS:
            # A retired route must never silently send this transcript to another provider.
            return
        try:
            self.create(job_id, **selection, automatic=True)
        except (OSError, ValueError):
            logger.exception("Cannot queue automatic transcript review for %s", job_id)

    def ready_for_translation(self, job: PipelineJob) -> bool:
        if not isinstance(job.options.get(AUTOMATIC_REVIEW_OPTION), dict):
            return True
        report = self.view(job.id)
        return bool(report and report["status"] == "completed" and not report["stale"]
                    and not self._needs_safe_apply(report))

    def require_ready_for_translation(self, job: PipelineJob) -> None:
        if self.ready_for_translation(job):
            return
        selection = job.options[AUTOMATIC_REVIEW_OPTION]
        if selection.get("provider") not in EXTERNAL_MODEL_DEFAULT_URLS:
            raise ValueError(
                f"작업 {job.id}의 전사 등록 당시 자동 검토 제공자를 더 이상 지원하지 않습니다. "
                "작업 상세에서 사용 가능한 모델로 전사 오탐 검토를 다시 실행하세요."
            )
        raise ValueError(
            f"작업 {job.id}은 전사 등록 시 자동 검토를 켰습니다. 작업 상세의 전사 오탐 검토에서 "
            "실패 여부를 확인하고 검토와 자동 반영이 끝난 후 번역을 시작하세요."
        )

    @staticmethod
    def _needs_safe_apply(report: dict[str, Any]) -> bool:
        return report["status"] == "completed" and report.get("auto_apply_safe", False) and any(
            not proposal["needs_audio"] and proposal["id"] not in report["applied_ids"]
            for proposal in report["proposals"]
        )

    def resume(self, job_id: str, review_id: str) -> dict[str, Any]:
        self._job(job_id)
        path = self._path(job_id, review_id)
        with exclusive_file_lock(path.with_suffix(".lock")):
            report = self._read(path)
            if report["status"] != "failed":
                raise ValueError("실패한 전사 검토만 재시도할 수 있습니다.")
            self._require_current(report)
            report.update(status="queued", error=None, updated_at=time.time())
            write_json_atomic(path, report)
        self._submit(path)
        return self.view(job_id, review_id)  # type: ignore[return-value]

    def _require_current(self, report: dict[str, Any]) -> PipelineJob:
        job = self._job(report["job_id"])
        if job.transcript_path != report["working_path"] or (
            sha256_file(Path(job.transcript_path)) != report["working_hash"]
        ):
            raise ValueError("검토 이후 전사가 변경되었습니다. 새 전사로 다시 검토하세요.")
        return job

    def _complete_batch(
        self, client: Any, batch: dict[str, Any], *, report: dict[str, Any],
        report_path: Path, batch_index: int,
    ) -> list[dict[str, Any]]:
        retry_batch = batch
        debug_dir = report_path.parent / "debug"
        debug_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        for attempt in range(2):
            debug_path = debug_dir / f"batch-{batch_index + 1:04d}-attempt-{attempt + 1}-{uuid4().hex}.json"
            record: dict[str, Any] = {
                "job_id": report["job_id"], "review_id": report["id"],
                "batch_index": batch_index, "batch_number": batch_index + 1, "attempt": attempt + 1,
                "purpose": "audio_review" if "audio_evidence" in batch else "transcript_review",
                "provider": report["provider"], "model": report["model"],
                "upstream_provider": report["upstream_provider"],
                "instruction_version": report["instruction_version"], "validator_version": REVIEW_VERSION,
                "started_at": time.time(), "status": "requesting",
                "request": review_request(retry_batch, system_prompt=report["system_prompt"]),
            }
            write_json_atomic(debug_path, record)

            def capture_exchange(exchange: Mapping[str, Any]) -> None:
                record.update(exchange)
                write_json_atomic(debug_path, record)

            previous_observer = None
            if isinstance(client, ExternalStructuredCompletionClient):
                previous_observer = client.exchange_observer
                client.exchange_observer = capture_exchange
            try:
                result = client.complete(record["request"])
                record.update(response=result, status="validating")
                write_json_atomic(debug_path, record)
                proposals = validate_proposals(result, batch, batch_index=batch_index)
                record["status"] = "passed"
                return proposals
            except Exception as error:
                record.update(
                    failure_stage=record["status"], status="failed",
                    error=self.sanitize_error(str(error)), error_type=type(error).__name__,
                    traceback="\n".join(self.sanitize_error(line) for line in traceback.format_exc().splitlines()),
                    validation_error=getattr(error, "details", None),
                )
                logger.warning(
                    "Transcript review job=%s review=%s batch=%s attempt=%s failed: %s; debug=%s",
                    report["job_id"], report["id"], batch_index + 1, attempt + 1, record["error"], debug_path,
                )
                if not isinstance(error, ValueError) or attempt or self.stop_event.is_set():
                    raise
                retry_batch = {**batch, "validation_feedback": {
                    "error": str(error),
                    "instruction": "Return a corrected complete JSON response for the same supplied segments. For speaker proposals leave suggested_text empty; for text proposals leave suggested_speaker empty. All supplied segments may be corrected. Each proposal MUST describe one local issue. Timing MUST contain exactly one supplied id with both suggestions empty. Joins MUST use at least two consecutive supplied ids from one continuous utterance. Each supplied id MUST appear at most once. You MUST NOT return alternative or overlapping joins.",
                }}
            finally:
                if isinstance(client, ExternalStructuredCompletionClient):
                    client.exchange_observer = previous_observer
                record["finished_at"] = time.time()
                write_json_atomic(debug_path, record)
        raise RuntimeError("transcript review retry exhausted")

    def _run(self, path: Path) -> None:
        with exclusive_file_lock(path.with_suffix(".lock")):
            report = self._read(path)
            if report["status"] not in {"queued", "running", "waiting_audio"} and not self._needs_safe_apply(report):
                return
            try:
                self._require_current(report)
                # Empty reviews and saved corrections need no provider credentials.
                pending_audio = any(item["status"] == "queued" for item in report["audio_jobs"])
                if report["completed_batches"] < len(report["batches"]) or pending_audio:
                    client = self.client_factory(
                        provider=report["provider"], model=report["model"],
                        upstream_provider=report["upstream_provider"],
                    )
                report.update(status="running", error=None, updated_at=time.time())
                write_json_atomic(path, report)
                while report["completed_batches"] < len(report["batches"]):
                    if self.stop_event.is_set():
                        report["status"] = "queued"
                        write_json_atomic(path, report)
                        return
                    index = report["completed_batches"]
                    batch = report["batches"][index]
                    proposals = self._complete_batch(
                        client, batch, report=report, report_path=path, batch_index=index,
                    )
                    self._require_current(report)
                    report["proposals"].extend(proposals)
                    report["completed_batches"] += 1
                    report["updated_at"] = time.time()
                    write_json_atomic(path, report)
                if pending_audio:
                    self._review_audio(report, client, path)
                report["status"] = "waiting_audio" if any(
                    item["status"] == "queued" for item in report["audio_jobs"]
                ) else "completed"
            except Exception as error:
                report.update(status="failed", error=self.sanitize_error(str(error)))
            report["updated_at"] = time.time()
            write_json_atomic(path, report)
        if report["status"] == "completed" and report.get("auto_apply_safe"):
            selected = [p["id"] for p in report["proposals"]
                        if not p["needs_audio"] and p["id"] not in report["applied_ids"]]
            if selected:
                try:
                    self.apply(report["job_id"], report["id"],
                               proposal_ids=selected, audio_confirmed=False)
                except (OSError, ValueError) as error:
                    with exclusive_file_lock(path.with_suffix(".lock")):
                        report = self._read(path)
                        report.update(status="failed", error=self.sanitize_error(str(error)),
                                      updated_at=time.time())
                        write_json_atomic(path, report)

    def queue_audio(self, job_id: str, review_id: str, proposal_id: str) -> dict[str, Any]:
        path = self._path(job_id, review_id)
        with exclusive_file_lock(path.with_suffix(".lock")):
            report = self._read(path)
            job = self._require_current(report)
            if report["status"] not in {"completed", "waiting_audio"}:
                raise ValueError("전사 검토가 완료된 후 재탐지할 수 있습니다.")
            proposal = next((p for p in report["proposals"] if p["id"] == proposal_id), None)
            if proposal is None or proposal_id in report["applied_ids"]:
                raise ValueError("재탐지할 수정안을 찾을 수 없습니다.")
            if any(
                item["proposal_id"] == proposal_id and item["status"] != "failed"
                for item in report["audio_jobs"]
            ):
                raise ValueError("해당 구간의 재탐지 작업이 이미 있습니다.")
            audio = self.create_audio_job(job, review_id=review_id, proposal=proposal)
            report["audio_jobs"].append({
                "job_id": audio.id, "proposal_id": proposal_id,
                "source_ids": proposal["source_ids"], "status": "queued", "error": None,
            })
            report.update(status="waiting_audio", updated_at=time.time())
            write_json_atomic(path, report)
        return self.view(job_id, review_id)  # type: ignore[return-value]

    def _review_audio(self, report: dict[str, Any], client: Any, path: Path) -> None:
        source = json.loads(Path(report["working_path"]).read_text(encoding="utf-8"))
        segments = validate_transcript(source)
        for index, item in enumerate(report["audio_jobs"]):
            if item["status"] != "queued" or self.stop_event.is_set():
                continue
            audio = self.store.get(item["job_id"])
            if audio is None or audio.status in {"failed", "blocked", "stopped"}:
                item.update(status="failed", error="음성 재탐지 작업을 확인하고 재시도하세요.")
                continue
            if audio.status != "transcription_completed":
                continue
            ids = set(item["source_ids"])
            positions = [n for n, s in enumerate(segments) if s["id"] in ids]
            if len(positions) != len(ids):
                raise ValueError("음성 재탐지 중 원본 구간이 변경되었습니다.")
            audio_payload = json.loads(Path(audio.transcript_path).read_text(encoding="utf-8"))
            batch = {
                "target_segments": [segments[n] for n in positions],
                "reference_context": [*segments[max(0, positions[0] - 5):positions[0]],
                                      *segments[positions[-1] + 1:positions[-1] + 4]],
                "issues": {value: ["audio_retranscribed"] for value in ids},
                "audio_evidence": {
                    "segments": validate_transcript(audio_payload),
                    "note": "Independent ASR evidence, not verified truth. Speaker labels are local to this new run; do not equate them to original speaker ids.",
                },
            }
            proposals = self._complete_batch(
                client, batch, report=report, report_path=path, batch_index=100000 + index,
            )
            for proposal in proposals:
                proposal["audio_job_id"] = audio.id
            report["proposals"] = [p for p in report["proposals"] if p["id"] != item["proposal_id"]]
            report["proposals"].extend(proposals)
            item.update(status="reviewed", transcript_segment_count=len(batch["audio_evidence"]["segments"]))
            self._require_current(report)
            write_json_atomic(path, report)

    def apply(
        self, job_id: str, review_id: str, *, proposal_ids: list[str], audio_confirmed: bool,
    ) -> dict[str, Any]:
        path = self._path(job_id, review_id)
        with exclusive_file_lock(path.with_suffix(".lock")):
            report = self._read(path)
            job = self._require_current(report)
            if report["status"] != "completed":
                raise ValueError("전사 검토와 음성 재탐지가 완료된 후 반영하세요.")
            selected = set(proposal_ids)
            proposals = [p for p in report["proposals"] if p["id"] in selected]
            if not selected or len(proposals) != len(selected) or selected.intersection(report["applied_ids"]):
                raise ValueError("반영할 수정안을 다시 선택하세요.")
            payload = json.loads(Path(job.transcript_path).read_text(encoding="utf-8"))
            updated = apply_proposals(payload, proposals, audio_confirmed=audio_confirmed)
            revision_id = uuid4().hex
            updated["revision"] = {
                "id": revision_id, "supersedes_revision_id": job.transcript_revision_id,
                "origin": "manual" if audio_confirmed else "automatic",
                "transcript_review_id": review_id,
                "provider": report["provider"], "model": report["model"],
            }
            destination = self.jobs_dir / job_id / "transcript-revisions" / revision_id / artifact_filename(job.source_rel, "transcript")
            write_json_atomic(destination, updated)
            options_hash = hashlib.sha256(json.dumps(job.options, sort_keys=True).encode()).hexdigest()
            saved = self.store.record_transcript_revision(
                revision_id=revision_id, job_id=job_id, audio_revision_id=job.audio_revision_id,
                remote_job_id=job.stt_job_id, backend=str(job.options.get("backend", "manual")),
                model_revision=report["model"], options_hash=options_hash,
                artifact_path=str(destination), content_hash=sha256_file(destination),
                origin="automatic" if not audio_confirmed else "manual",
                status=None, chunks_total=len(updated["segments"]),
                expected_transcript_path=job.transcript_path,
            )
            if not saved:
                raise ValueError("전사가 변경되어 수정안을 반영하지 않았습니다.")
            report["applied_ids"].extend(proposal_ids)
            report.update(working_path=str(destination), working_hash=sha256_file(destination), updated_at=time.time())
            write_json_atomic(path, report)
            self.store.add_event(
                job_id, "info", "external transcript review corrections applied",
                event_code="transcription.review_applied", phase="transcription",
                payload={"review_id": review_id, "revision_id": revision_id,
                         "proposal_count": len(proposals), "provider": report["provider"],
                         "model": report["model"]},
            )
        return self.view(job_id, review_id)  # type: ignore[return-value]
