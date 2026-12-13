"""Move waiting draft-only legacy jobs into the independent phase pipeline.

Run with the Backend stopped, using its normal environment and volumes.
The original job becomes a completed transcription; a new draft job inherits
the transcript and any valid partial translation checkpoint.
"""

from __future__ import annotations

import argparse
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from stt_to_subtitle.artifacts import artifact_path
from stt_to_subtitle.backend_config import BackendSettings
from stt_to_subtitle.files import copy_files_atomic
from stt_to_subtitle.orchestrator import SubtitleOrchestrator


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--expect", type=int, default=80)
    args = parser.parse_args()

    settings = BackendSettings.from_env()
    service = SubtitleOrchestrator(settings)
    store = service.store
    candidates = [
        job for job in store.list_jobs(limit=None)
        if job.operation == "full"
        and job.status in {"transcribed", "translation_running"}
        and job.phase == "translation"
        and job.state in {"waiting", "running"}
        and not job.job_stop_requested
        and not job.translation_pause_requested
        and (job.lease_owner is None or job.status == "translation_running")
        and job.options.get("translation_prompt", {}).get("translation_mode")
        == "draft_only"
    ]
    if len(candidates) != args.expect:
        raise RuntimeError(
            f"expected {args.expect} legacy draft jobs, found {len(candidates)}"
        )
    all_jobs = store.list_jobs(limit=None)
    parent_ids = {job.id for job in candidates}
    existing_children = [
        job.id for job in all_jobs
        if job.options.get("pipeline_parent_job_id") in parent_ids
    ]
    if existing_children:
        raise RuntimeError(
            f"{len(existing_children)} candidate parents already have children"
        )

    checkpoints: dict[str, Path] = {}
    total_items = 0
    for job in candidates:
        if not job.transcript_path:
            raise RuntimeError(f"missing transcript path for {job.id}")
        payload, segments, _ = service._load_translation_transcript(
            Path(job.transcript_path)
        )
        if not isinstance(payload, dict) or not segments:
            raise RuntimeError(f"empty transcript for {job.id}")
        if job.translation_path:
            source = Path(job.translation_path)
            items, ignored, checkpoint = service._read_translation_checkpoint(
                source, {str(segment["id"]) for segment in segments}
            )
            if checkpoint is None or ignored or not items:
                raise RuntimeError(f"invalid partial translation for {job.id}")
            checkpoints[job.id] = source
            total_items += len(items)

    print(
        f"preflight: {len(candidates)} jobs, "
        f"{len(checkpoints)} checkpoints, {total_items} preserved items"
    )
    if not args.apply:
        return

    database = settings.state_dir / "jobs.sqlite3"
    backup_dir = settings.state_dir / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = backup_dir / f"jobs-before-legacy-drafts-{stamp}.sqlite3"
    if backup.exists():
        raise RuntimeError(f"backup already exists: {backup}")
    with sqlite3.connect(database) as source, sqlite3.connect(backup) as target:
        source.backup(target)
        result = target.execute("PRAGMA quick_check").fetchone()[0]
        if result != "ok":
            raise RuntimeError(f"backup integrity check failed: {result}")
    print(f"backup: {backup}")

    for job in candidates:
        prompt = job.options["translation_prompt"]
        child = service._create_independent_translation_job(
            job,
            operation="draft_translate",
            prompt_snapshot=prompt,
            execution_mode=str(
                job.options.get("translation_execution_mode", "batch")
            ),
        )
        fields: dict[str, object] = {}
        if job.id in checkpoints:
            destination = artifact_path(
                settings.jobs_dir, child.id, child.source_rel, "translation"
            )
            copy_files_atomic(((checkpoints[job.id], destination),), overwrite=False)
            fields = {
                "translation_path": str(destination),
                "translation_chunks_total": job.translation_chunks_total,
                "translation_chunks_completed": job.translation_chunks_completed,
            }
        store.update(
            job.id,
            operation="transcribe",
            status="transcription_completed",
            translation_path=None,
            translation_chunks_total=0,
            translation_chunks_completed=0,
        )
        store.add_event(
            job.id,
            "info",
            "legacy waiting draft moved to an independent draft job",
            event_code="pipeline.phase.migrated",
            phase="transcription",
            payload={"draft_job_id": child.id},
        )
        store.update(child.id, status="transcribed", **fields)

    with sqlite3.connect(database) as connection:
        result = connection.execute("PRAGMA quick_check").fetchone()[0]
        if result != "ok":
            raise RuntimeError(f"database integrity check failed: {result}")
        migrated = connection.execute(
            "SELECT count(*) FROM jobs WHERE operation = 'draft_translate' "
            "AND status = 'transcribed' AND "
            "json_extract(options_json, '$.pipeline_parent_job_id') IN "
            f"({','.join('?' for _ in parent_ids)})",
            tuple(parent_ids),
        ).fetchone()[0]
    if migrated != len(candidates):
        raise RuntimeError(
            f"expected {len(candidates)} migrated drafts, found {migrated}"
        )
    print(f"migrated: {migrated} draft jobs; checkpoint items: {total_items}")


if __name__ == "__main__":
    main()
