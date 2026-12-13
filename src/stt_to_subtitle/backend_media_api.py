"""Media library and safe media asset API routes."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, StreamingResponse

from .backend_common import public_value, service_from_request
from .backend_config import group_multipart_media
from .job_state import JobPhase, JobState, display_phase_for_job
from .job_store import MediaJobHistory, PipelineJob
from .job_workflow import workflow_primary_path, workflow_root_id
from .media_display import decorate_media_listing, flatten_media_display_folders
from .media_preview import (
    guess_media_type,
    iter_file_range,
    parse_byte_range,
    read_subtitle_text,
    srt_to_webvtt,
)
from .subtitle_validation import parse_subtitle, render_webvtt


router = APIRouter(prefix="/api/v1/media")


def _current_stages(
    jobs: list[PipelineJob],
) -> tuple[PipelineJob | None, list[PipelineJob]]:
    """Use the current transcription revision and its linked translation jobs."""
    candidates = [
        job for job in jobs
        if not job.is_test and not job.options.get("comparison_id")
        and job.operation != "extract"
    ]
    transcription = max(
        (job for job in candidates if job.operation in {"transcribe", "full"}),
        key=lambda job: job.created_at,
        default=None,
    )
    if transcription:
        candidates = [
            job for job in candidates
            if job.created_at >= transcription.created_at and not (
                job.operation == "draft_translate"
                and transcription.transcript_revision_id
                and job.options.get("input_transcript_revision_id")
                and job.options["input_transcript_revision_id"]
                != transcription.transcript_revision_id
            )
        ]
        jobs_by_id = {job.id: job for job in candidates}
        # Orphaned descendants may reference a different run or an older revision.
        candidates = [
            job for job in candidates
            if workflow_root_id(job, jobs_by_id) == transcription.id
            or not job.options.get("pipeline_parent_job_id")
        ]
    path = workflow_primary_path(candidates)
    translations = [
        job for job in path
        if job.operation != "transcribe"
        and job.phase not in {JobPhase.EXTRACTION, JobPhase.TRANSCRIPTION}
    ]
    return transcription, translations


def _media_status(
    source: Path, media: dict[str, Any], history: MediaJobHistory,
) -> dict[str, Any]:
    transcription, translations = _current_stages(history.jobs)
    transcribed = bool(
        transcription and (
            transcription.state == JobState.DONE or transcription in translations
        )
    )
    publication_id = history.publication_job_id
    if not publication_id:
        # Before publication records, only an output beside the media was public.
        publication_id = next((
            job.id for job in history.jobs
            if job.status == "completed" and (
                job.srt_path == str(source.with_suffix(".ko.srt"))
                or job.ass_path == str(source.with_suffix(".ko.ass"))
            )
        ), None)
    formats = media["localized_subtitle_formats"]
    missing = [
        extension for extension in ("srt", "ass")
        if publication_id and extension not in formats
    ]
    has_system_subtitle = bool(publication_id and formats)
    publication_status = "none"
    if publication_id:
        publication_status = "missing" if missing else "published"
    latest_result = next((
        job for job in reversed(translations) if job.state == JobState.DONE
    ), None)
    unpublished_id = None
    if latest_result and (
        latest_result.id != publication_id or history.has_newer_generation
    ):
        unpublished_id = latest_result.id
    return {
        "latest_transcription_job_id": transcription.id if transcription else None,
        "latest_transcription_job_status": transcription.status if transcription else None,
        "latest_transcription_job_state": transcription.state if transcription else None,
        "has_completed_transcription": transcribed,
        "translation_stages": [
            {
                "job_id": job.id,
                "phase": display_phase_for_job(job.phase, job.operation, job.options),
                "state": job.state,
            }
            for job in translations
        ],
        "has_system_subtitle": has_system_subtitle,
        "has_untracked_subtitle": bool(formats and not publication_id),
        "latest_subtitle_job_id": publication_id if has_system_subtitle else None,
        "publication_job_id": publication_id,
        "publication_status": publication_status,
        "missing_subtitle_formats": missing,
        "unpublished_job_id": unpublished_id,
    }


def _summarize_parts(
    media: dict[str, Any], parts: list[dict[str, Any]], jobs: dict[str, PipelineJob],
) -> None:
    """Keep card-level fields for existing clients. Each part has its own stages."""
    for key in ("has_system_subtitle", "has_completed_transcription"):
        media[key] = all(part[key] for part in parts)
    for key in ("has_untracked_subtitle", "can_start_transcription"):
        media[key] = any(part[key] for part in parts)
    blockers = {part["transcription_registration_blocker"] for part in parts}
    media["transcription_registration_blocker"] = next((
        key for key in (None, "existing_job", "completed", "output_exists")
        if key in blockers
    ), None)
    statuses = {part["publication_status"] for part in parts}
    if "missing" in statuses:
        media["publication_status"] = "missing"
    else:
        media["publication_status"] = parts[0]["publication_status"] if len(statuses) == 1 else "partial"
    media["missing_subtitle_formats"] = [
        extension for extension in ("srt", "ass")
        if any(extension in part["missing_subtitle_formats"] for part in parts)
    ]
    for key in ("latest_transcription_job_id", "latest_subtitle_job_id"):
        latest = max(
            (jobs[part[key]] for part in parts if part[key]),
            key=lambda job: (job.status_updated_at, job.created_at),
            default=None,
        )
        media[key] = latest.id if latest else None
    if not media["has_system_subtitle"]:
        media["latest_subtitle_job_id"] = None
    transcription = jobs.get(media["latest_transcription_job_id"])
    media["latest_transcription_job_status"] = (
        transcription.status if transcription else None
    )
    media["latest_transcription_job_state"] = (
        transcription.state if transcription else None
    )


def _decorate_subtitle_provenance(
    service: Any,
    listing: dict[str, Any],
) -> dict[str, Any]:
    files = listing["files"]
    histories = service.store.media_job_history({
        part["path"] for media in files for part in media.get("parts", [media])
    })
    latest_jobs = {
        source: history.jobs[0] for source, history in histories.items() if history.jobs
    }
    jobs = {job.id: job for history in histories.values() for job in history.jobs}
    for media in files:
        parts = media.get("parts", [media])
        for part in parts:
            source = part["path"]
            part.update(_media_status(
                service.library.root / source, part, histories[source],
            ))
            blocker = service.job_source_registration_blocker(
                source,
                force_overwrite=False,
                operation="transcribe",
                latest_jobs=latest_jobs,
            )
            part["can_start_transcription"] = blocker is None
            part["transcription_registration_blocker"] = blocker
        if "parts" in media:
            _summarize_parts(media, parts, jobs)
    return listing


@router.get("")
def browse_media(
    request: Request,
    folder: str = "",
    q: str = "",
    actor: str = "",
    folder_sort: str = "name",
    file_sort: str = "filename",
    folder_offset: int = Query(default=0, ge=0),
    folder_limit: int | None = Query(default=None, ge=1, le=100),
) -> dict[str, Any]:
    service = service_from_request(request)
    library = service.library
    try:
        listing = (
            library.search_media(
                title_query=q,
                actor_query=actor,
                relative_directory=folder,
            )
            if q.strip() or actor.strip()
            else library.browse(folder)
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    listing = flatten_media_display_folders(
        library,
        listing,
        service.path_display_rules,
    )
    listing["files"] = group_multipart_media(listing.get("files", []))
    try:
        listing = decorate_media_listing(
            library,
            listing,
            service.path_display_rules,
            folder_sort=folder_sort,
            folder_offset=folder_offset,
            folder_limit=folder_limit,
            file_sort=file_sort,
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    listing = _decorate_subtitle_provenance(service, listing)
    return public_value(listing)


@router.get("/actors")
def actor_library(
    request: Request,
    folder: str = "av/japan",
) -> dict[str, Any]:
    entries = service_from_request(request).library.actor_library_entries(folder)
    return {"items": public_value(entries), "total": len(entries)}


@router.get("/actor-profile")
def actor_profile(request: Request, folder: str) -> dict[str, str | None]:
    try:
        path = service_from_request(request).library.actor_profile_for_directory(folder)
    except ValueError as error:
        raise HTTPException(status_code=404, detail="actor profile not found") from error
    return {"path": path}


@router.get("/posters/{poster_path:path}")
def poster(poster_path: str, request: Request) -> FileResponse:
    try:
        path = service_from_request(request).library.resolve_poster(poster_path)
    except ValueError as error:
        raise HTTPException(status_code=404, detail="poster not found") from error
    return FileResponse(path)


@router.get("/actors/{actor_path:path}")
def actor_image(actor_path: str, request: Request) -> FileResponse:
    try:
        path = service_from_request(request).library.resolve_actor_image(actor_path)
    except ValueError as error:
        raise HTTPException(status_code=404, detail="actor image not found") from error
    return FileResponse(path)


@router.api_route("/file", methods=["GET", "HEAD"])
def media_file(request: Request, path: str = Query(...)) -> Response:
    try:
        source = service_from_request(request).library.resolve_file(path)
    except ValueError as error:
        raise HTTPException(status_code=404, detail="media file not found") from error
    size = source.stat().st_size
    headers = {"Accept-Ranges": "bytes", "Cache-Control": "private, no-cache"}
    try:
        byte_range = parse_byte_range(request.headers.get("range"), size)
    except (OverflowError, ValueError):
        return Response(
            status_code=416,
            headers={**headers, "Content-Range": f"bytes */{size}"},
        )
    start, end = byte_range if byte_range is not None else (0, size - 1)
    status_code = 206 if byte_range is not None else 200
    headers["Content-Length"] = str(max(0, end - start + 1))
    if byte_range is not None:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    if request.method == "HEAD":
        return Response(
            status_code=status_code,
            media_type=guess_media_type(source.name),
            headers=headers,
        )
    return StreamingResponse(
        iter_file_range(source, start, end),
        status_code=status_code,
        media_type=guess_media_type(source.name),
        headers=headers,
    )


@router.get("/external-subtitles.vtt")
def external_subtitles(request: Request, path: str) -> Response:
    try:
        subtitles = service_from_request(request).library.external_subtitles(path)
        if not subtitles:
            raise FileNotFoundError("external subtitle not found")
        content = (
            srt_to_webvtt(read_subtitle_text(subtitles[0]))
            if subtitles[0].suffix.lower() == ".srt"
            else render_webvtt(parse_subtitle(subtitles[0]))
        )
    except (OSError, UnicodeError, ValueError) as error:
        raise HTTPException(status_code=404, detail="external subtitle not found") from error
    return Response(content, media_type="text/vtt")
