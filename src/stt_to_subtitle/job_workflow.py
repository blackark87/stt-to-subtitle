"""Shared projection of the job chain shown in the library and job views."""

from __future__ import annotations

from typing import Mapping, Sequence

from .job_store import PipelineJob


_WORKFLOW_OPERATION_ORDER = {
    "extract": 0,
    "transcribe": 1,
    "full": 1,
    "translate": 2,
    "draft_translate": 2,
    "review_translate": 3,
    "external_review": 4,
}


def _parent_id(job: PipelineJob) -> str:
    return str(job.options.get("pipeline_parent_job_id") or "")


def _lineage(
    job: PipelineJob, jobs_by_id: Mapping[str, PipelineJob],
) -> list[PipelineJob]:
    path = [job]
    seen = {job.id}
    while parent := jobs_by_id.get(_parent_id(path[-1])):
        if parent.id in seen:
            break
        seen.add(parent.id)
        path.append(parent)
    path.reverse()
    return path


def workflow_root_id(
    job: PipelineJob, jobs_by_id: Mapping[str, PipelineJob],
) -> str:
    return _lineage(job, jobs_by_id)[0].id


def workflow_primary_path(workflow_jobs: Sequence[PipelineJob]) -> list[PipelineJob]:
    """Prefer unfinished leaves, then the deepest and most recent result."""
    if not workflow_jobs:
        return []
    jobs_by_id = {job.id: job for job in workflow_jobs}
    parent_ids = {_parent_id(job) for job in workflow_jobs}
    leaves = [job for job in workflow_jobs if job.id not in parent_ids]
    return max(
        (_lineage(job, jobs_by_id) for job in leaves or workflow_jobs),
        key=lambda path: (
            path[-1].state != "done",
            len(path),
            _WORKFLOW_OPERATION_ORDER.get(path[-1].operation, 0),
            path[-1].updated_at,
            path[-1].created_at,
            path[-1].id,
        ),
    )
