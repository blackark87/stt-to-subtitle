"use client";

import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { useCallback, useEffect, useMemo, useState } from "react";
import { Icon } from "@/components/Icon";
import { Freshness } from "@/components/Freshness";
import { LoadingOverlay } from "@/components/LoadingOverlay";
import { Pagination } from "@/components/Pagination";
import { api, type MediaPart, type MediaFolder } from "@/lib/api";
import { phaseLabel, stateLabel } from "@/lib/domain";
import { filterKey, matchingParts, stageFilters, subtitleFilters } from "@/lib/mediaStatus";
import { useLiveQuery } from "@/lib/useLiveQuery";

const MEDIA_INTERVAL_MS = 15000;
const FOLDER_PAGE_SIZE = 20;
type TranscriptionBackend = "whisperjav" | "hybrid";
type FolderSort = "name" | "modified_desc" | "modified_asc";
type MediaSort = "filename" | "created_desc" | "modified_desc" | "modified_asc" | "nfo_title" | "nfo_release_desc";

function duration(seconds: number | null): string {
  if (!seconds || seconds <= 0) return "재생 시간 미확인";
  const total = Math.round(seconds);
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  return h > 0 ? `${h}시간 ${m}분` : `${m}분`;
}

function folderModifiedAt(value: number | null): string {
  if (value == null) return "수정일 미확인";
  return new Date(value * 1000).toLocaleDateString("ko-KR", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  });
}

function JobBadge({ part, id, tone, label }: {
  part: MediaPart; id: string; tone: string; label: string;
}) {
  return (
    <Link
      className={`b subtitle-job-link ${tone}`}
      href={`/jobs/${encodeURIComponent(id)}`}
      prefetch={false}
      aria-label={`${part.name} · ${label} 작업 상세 보기`}
    >
      {label}
    </Link>
  );
}

function stateTone(state: string): string {
  if (state === "done") return "ok";
  if (state === "failed") return "bad";
  if (state === "running") return "run";
  if (state === "waiting") return "wait";
  return "hold";
}

function PartStatus({ part }: { part: MediaPart }) {
  const state = part.has_completed_transcription ? "done" : part.latest_transcription_job_state;
  const missing = part.missing_subtitle_formats.join("·").toUpperCase();
  return (
    <div className="ma media-subtitle-status">
      {part.latest_transcription_job_id && state ? (
        <JobBadge part={part} id={part.latest_transcription_job_id} tone={stateTone(state)}
          label={part.latest_transcription_job_status === "extracting"
            ? "음원 추출 중" : `전사 ${stateLabel(state)}`} />
      ) : !part.translation_stages.length ? <span className="b">미전사</span> : null}
      {part.translation_stages.map(({ job_id, phase, state }) => (
        <JobBadge key={job_id} part={part} id={job_id} tone={stateTone(state)}
          label={`${phaseLabel(phase)} ${stateLabel(state)}`} />
      ))}
      {part.publication_job_id ? (
        <JobBadge part={part} id={part.publication_job_id} tone={missing ? "bad" : "ok"}
          label={missing ? `${missing} 누락` : "게시 완료"} />
      ) : null}
      {part.unpublished_job_id ? (
        <JobBadge part={part} id={part.unpublished_job_id} tone="wait" label="미게시 결과" />
      ) : null}
      {part.has_external_subtitle ? (
        <span className="b line" title={part.external_subtitle_formats.join(", ").toUpperCase()}>
          외부 자막
        </span>
      ) : null}
      {part.has_untracked_subtitle ? (
        <span className="b hold" title={`게시 기록 없음 · ${part.localized_subtitle_formats.join(", ").toUpperCase()}`}>
          출처 미확인 자막
        </span>
      ) : null}
    </div>
  );
}

function MultipartStatus({ parts, total }: { parts: MediaPart[]; total: number }) {
  const published = parts.filter((part) => part.publication_status === "published").length;
  const missing = parts.filter((part) => part.publication_status === "missing").length;
  return (
    <details className="media-parts">
      <summary>
        {parts.length === total ? `${total}개 파트` : `${total}개 중 ${parts.length}개`} · 게시 {published}
        {missing ? <span className="b bad">누락 {missing}</span> : null}
      </summary>
      {parts.map((part) => (
        <div key={part.path}>
          <strong>{part.name}</strong>
          <PartStatus part={part} />
        </div>
      ))}
    </details>
  );
}

export default function MediaPage() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const folder = searchParams.get("folder") ?? "";
  const [view, setView] = useState<"list" | "grid">("list");
  const query = searchParams.get("q") ?? "";
  const subtitleValue = searchParams.get("subtitle");
  const subtitle = filterKey(subtitleFilters, subtitleValue === "done" ? "system" : subtitleValue);
  const stage = filterKey(stageFilters, searchParams.get("stage"));
  const [backend, setBackend] = useState<TranscriptionBackend>(() => (
    searchParams.get("backend") === "whisperjav" ? "whisperjav" : "hybrid"
  ));
  const sortValue = searchParams.get("sort")
    ?? searchParams.get("file_sort")
    ?? searchParams.get("folder_sort");
  const mediaSort: MediaSort = sortValue === "created_desc"
    || sortValue === "modified_desc"
    || sortValue === "modified_asc"
    || sortValue === "nfo_title"
    || sortValue === "nfo_release_desc"
    ? sortValue
    : "filename";
  const folderSort: FolderSort = mediaSort === "modified_desc" || mediaSort === "modified_asc"
    ? mediaSort
    : "name";
  const fileSort: MediaSort = mediaSort;
  const folderPageValue = Number(searchParams.get("folder_page") ?? "1");
  const folderPage = Number.isSafeInteger(folderPageValue) && folderPageValue > 0
    ? folderPageValue
    : 1;
  const folderOffset = (folderPage - 1) * FOLDER_PAGE_SIZE;
  const [selected, setSelected] = useState<ReadonlySet<string>>(new Set());
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);

  const updateLocation = (
    changes: Record<string, string | null>,
    { push = false }: { push?: boolean } = {},
  ) => {
    const params = new URLSearchParams(searchParams.toString());
    const resetsFolderPage = ["folder", "q", "sort", "folder_sort", "file_sort"].some((key) => (
      Object.prototype.hasOwnProperty.call(changes, key)
    ));
    if (
      resetsFolderPage
      && !Object.prototype.hasOwnProperty.call(changes, "folder_page")
    ) {
      params.delete("folder_page");
    }
    Object.entries(changes).forEach(([key, value]) => {
      if (value) params.set(key, value);
      else params.delete(key);
    });
    const suffix = params.toString();
    const href = suffix ? `/media?${suffix}` : "/media";
    if (push) router.push(href);
    else router.replace(href, { scroll: false });
    setSelected(new Set());
    setNotice(null);
  };

  const changeBackend = (nextBackend: TranscriptionBackend) => {
    const params = new URLSearchParams(window.location.search);
    if (nextBackend === "whisperjav") params.set("backend", nextBackend);
    else params.delete("backend");
    const suffix = params.toString();
    window.history.replaceState(null, "", suffix ? `/media?${suffix}` : "/media");
    setBackend(nextBackend);
    setNotice(null);
  };

  const fetcher = useCallback(
    () => api.media({
      folder,
      q: query,
      folderSort,
      fileSort,
      folderOffset,
      folderLimit: FOLDER_PAGE_SIZE,
    }),
    [fileSort, folder, folderOffset, folderSort, query],
  );
  const { data, status, error, updatedAt, refreshing, refresh } = useLiveQuery(fetcher, MEDIA_INTERVAL_MS);
  const transcribers = useLiveQuery(useCallback(() => api.transcribers(), []), MEDIA_INTERVAL_MS);
  const readyBackends = useMemo(() => {
    const available = new Set<TranscriptionBackend>();
    for (const transcriber of transcribers.data?.items ?? []) {
      if (!transcriber.enabled || transcriber.status !== "ready") continue;
      for (const [name, detail] of Object.entries(transcriber.backends ?? {})) {
        if ((name === "hybrid" || name === "whisperjav") && detail.status === "ready") {
          available.add(name);
        }
      }
    }
    return available;
  }, [transcribers.data?.items]);
  const backendCapabilitiesPending = (transcribers.data?.items ?? []).some(
    (transcriber) => transcriber.enabled
      && (transcriber.status === "unknown"
        || transcriber.status === "checking"
        || (transcriber.status === "ready" && transcriber.backends === null)),
  );
  const backendAvailabilityKnown = transcribers.status === "ok" && !backendCapabilitiesPending;
  const backendAvailable = !backendAvailabilityKnown || readyBackends.has(backend);
  const unavailableBackendMessage = backend === "whisperjav"
    ? "현재 연결된 전사 런타임에서 WhisperJAV를 사용할 수 없습니다."
    : "현재 연결된 전사 런타임에서 Hybrid를 사용할 수 없습니다.";

  const files = useMemo(() => (data?.files ?? []).flatMap((file) => {
    const parts = matchingParts(file, stage, subtitle);
    return parts.length ? [{ file, parts }] : [];
  }), [data, stage, subtitle]);
  const hasNfoTitles = data?.files.some((file) => Boolean(file.nfo_title));
  const hasNfoReleaseDates = data?.files.some((file) => Boolean(file.nfo_release_date));

  useEffect(() => {
    if (!data) return;
    const unavailable = (mediaSort === "nfo_title" && !hasNfoTitles)
      || (mediaSort === "nfo_release_desc" && !hasNfoReleaseDates);
    if (!unavailable) return;
    const params = new URLSearchParams(searchParams.toString());
    params.delete("sort");
    params.delete("file_sort");
    params.delete("folder_sort");
    const suffix = params.toString();
    router.replace(suffix ? `/media?${suffix}` : "/media", { scroll: false });
  }, [data, hasNfoReleaseDates, hasNfoTitles, mediaSort, router, searchParams]);

  const visiblePaths = files.flatMap(({ parts }) => parts.map((part) => part.path));
  const selectedPaths = visiblePaths.filter((path) => selected.has(path));

  const folders = useMemo(() => {
    return data?.folders ?? [];
  }, [data?.folders]);
  const folderTotal = data?.folder_total ?? folders.length;
  const folderPageCount = Math.max(1, Math.ceil(folderTotal / FOLDER_PAGE_SIZE));

  useEffect(() => {
    if (!data || folderPage <= folderPageCount) return;
    const params = new URLSearchParams(searchParams.toString());
    if (folderPageCount <= 1) params.delete("folder_page");
    else params.set("folder_page", String(folderPageCount));
    const suffix = params.toString();
    router.replace(suffix ? `/media?${suffix}` : "/media", { scroll: false });
  }, [data, folderPage, folderPageCount, router, searchParams]);

  const toggle = (parts: MediaPart[]) => {
    setSelected((current) => {
      const next = new Set(current);
      const remove = parts.every((part) => current.has(part.path));
      for (const { path } of parts) {
        if (remove) next.delete(path);
        else next.add(path);
      }
      return next;
    });
  };

  const start = async () => {
    if (!selectedPaths.length) return;
    if (!backendAvailable) {
      setActionError(unavailableBackendMessage);
      return;
    }
    setBusy(true);
    setActionError(null);
    setNotice(null);
    try {
      const { created, skipped } = await api.createJobs({
        source_rels: selectedPaths,
        operation: "transcribe",
        options: { backend },
      });
      setNotice(`전사 ${created}건을 등록했습니다.${skipped ? ` 기존 작업·자막 ${skipped}건은 제외했습니다.` : ""}`);
      setSelected(new Set());
      await refresh();
    } catch (reason) {
      setActionError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setBusy(false);
    }
  };

  const enter = (path: string) => {
    updateLocation({ folder: path || null }, { push: true });
  };

  const goToFolderPage = (nextPage: number) => {
    updateLocation(
      { folder_page: nextPage <= 1 ? null : String(nextPage) },
      { push: true },
    );
  };

  return (
    <>
      <LoadingOverlay
        active={refreshing || busy}
        message={busy ? "작업 요청을 처리하는 중입니다" : "미디어 파일을 스캔하는 중입니다"}
        detail={busy ? "선택한 파일을 작업 목록에 등록하고 있습니다." : "폴더의 파일과 메타데이터를 확인하고 있습니다. 잠시만 기다려 주세요."}
      />
      <header className="topbar">
        <h1>미디어</h1>
        <span className="topbar-spacer" />
        <Freshness status={status} updatedAt={updatedAt} error={error} refreshing={refreshing} />
        <button type="button" className="btn sec" disabled={refreshing} onClick={() => void refresh()}>
          <Icon name="refresh" size={14} />
          새로고침
        </button>
      </header>

      <div className="content">
        <section className="card explore-card" aria-label="미디어 탐색">
          <div className="card-body search-panel">
            <form className="media-search-form" onSubmit={(event) => {
              event.preventDefault();
              const form = new FormData(event.currentTarget);
              updateLocation({ q: String(form.get("q") ?? "").trim() || null });
            }}>
              <label className="f media-search">
                <input key={query} name="q" type="search" className="ctl" defaultValue={query} aria-label="제목, 파일명, 배우 검색" placeholder="제목, 파일명, 배우 검색" />
              </label>
              <button type="submit" className="btn sec"><Icon name="search" size={14} />검색</button>
            </form>
            <div className="btns">
              <label className="compact-field">
                <span>현재 작업 단계</span>
                <select className="ctl" value={stage}
                  onChange={(event) => updateLocation({ stage: event.target.value === "all" ? null : event.target.value })}>
                  {Object.entries(stageFilters).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
                </select>
              </label>
              <label className="compact-field">
                <span>자막 상태</span>
                <select className="ctl" value={subtitle}
                  onChange={(event) => updateLocation({ subtitle: event.target.value === "all" ? null : event.target.value })}>
                  {Object.entries(subtitleFilters).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
                </select>
              </label>
            </div>
            <nav className="breadcrumbs" aria-label="현재 폴더 경로">
              {(data?.breadcrumbs ?? []).map((crumb) => (
                <button
                  key={crumb.path}
                  type="button"
                  aria-current={crumb.path === folder ? "location" : undefined}
                  onClick={() => enter(crumb.path)}
                >
                  {crumb.name}
                </button>
              ))}
            </nav>
          </div>
        </section>

        {folderTotal > 0 ? (
          <section className="card" aria-labelledby="folder-title">
            <div className="card-head">
              <div>
                <h2 id="folder-title">하위 폴더</h2>
                <span className="sub m" title={`${folders.length}개 표시 · 전체 ${folderTotal}개`}>
                  {folders.length}개 표시 · 전체 {folderTotal}개
                </span>
              </div>
            </div>
            <div className="card-body folder-grid">
              {folders.map((item: MediaFolder) => (
                <button key={item.path} type="button" className="folder-button" onClick={() => enter(item.path)}>
                  {item.actor_image_path ? (
                    <span className="folder-profile">
                      {/* eslint-disable-next-line @next/next/no-img-element */}
                      <img src={api.actorImageUrl(item.actor_image_path)} alt="" loading="lazy" />
                    </span>
                  ) : <span className="folder-icon"><Icon name="folder" size={18} /></span>}
                  <span className="folder-copy">
                    <strong title={item.display_path ?? item.path}>{item.display_name ?? item.name}</strong>
                    <small>{folderModifiedAt(item.modified_at)}</small>
                  </span>
                  <Icon name="chevron_right" size={14} />
                </button>
              ))}
            </div>
            <Pagination
              currentPage={folderPage}
              pageSize={FOLDER_PAGE_SIZE}
              totalItems={folderTotal}
              onPageChange={goToFolderPage}
              ariaLabel="하위 폴더 페이지 이동"
            />
          </section>
        ) : null}

        <section className="card" aria-labelledby="files-title">
          <div className="card-head file-toolbar">
            <div>
              <h2 id="files-title">파일</h2>
              <span className="sub m">{files.length} / {data?.files.length ?? 0}개</span>
            </div>
            <div className="btns">
              <div className="seg" role="group" aria-label="파일 보기 방식">
                <button type="button" className={view === "list" ? "on" : ""} aria-pressed={view === "list"} onClick={() => setView("list")}>목록</button>
                <button type="button" className={view === "grid" ? "on" : ""} aria-pressed={view === "grid"} onClick={() => setView("grid")}>포스터</button>
              </div>
              <label className="compact-field">
                <span>정렬</span>
                <select
                  className="ctl"
                  value={mediaSort}
                  onChange={(event) => updateLocation({
                    sort: event.target.value === "filename" ? null : event.target.value,
                    file_sort: null,
                    folder_sort: null,
                  })}
                >
                  <option value="filename">이름순</option>
                  <option value="created_desc">파일 생성일 최신순</option>
                  <option value="modified_desc">수정일 최신순</option>
                  <option value="modified_asc">수정일 오래된순</option>
                  {hasNfoTitles ? <option value="nfo_title">NFO 제목순</option> : null}
                  {hasNfoReleaseDates ? <option value="nfo_release_desc">NFO 출시일 최신순</option> : null}
                </select>
              </label>
              <label className="compact-field">
                <span>전사 모델</span>
                <select
                  className="ctl"
                  value={backend}
                  onChange={(event) => {
                    changeBackend(event.target.value === "whisperjav" ? "whisperjav" : "hybrid");
                  }}
                >
                  <option value="whisperjav" disabled={backendAvailabilityKnown && !readyBackends.has("whisperjav")}>
                    WhisperJAV{backendAvailabilityKnown && !readyBackends.has("whisperjav") ? " (사용 불가)" : ""}
                  </option>
                  <option value="hybrid" disabled={backendAvailabilityKnown && !readyBackends.has("hybrid")}>
                    Hybrid{backendAvailabilityKnown && !readyBackends.has("hybrid") ? " (사용 불가)" : ""}
                  </option>
                </select>
              </label>
              <button type="button" className="btn sec" onClick={() => setSelected(new Set(visiblePaths))} disabled={!files.length}>
                전체 선택
              </button>
              <button type="button" className="btn sec" onClick={() => setSelected(new Set())} disabled={!selectedPaths.length}>
                선택 해제
              </button>
              <button type="button" className="btn" disabled={!selectedPaths.length || busy || !backendAvailable} onClick={() => void start()}>
                <Icon name="play" size={14} />
                {busy ? "요청 중" : `${selectedPaths.length}건 전사 시작`}
              </button>
            </div>
          </div>
          <div className="card-body">
            {!backendAvailable ? <p className="notice error" role="status">{unavailableBackendMessage}</p> : null}
            {notice ? <p className="notice success" role="status">{notice} <Link href="/jobs">작업 목록 보기</Link></p> : null}
            {actionError ? <p className="notice error" role="alert">{actionError}</p> : null}
            {files.length === 0 ? (
              <div className="empty-state">
                <Icon name="folder" size={24} />
                <strong>표시할 파일이 없습니다</strong>
                <span>검색어나 작업 단계, 자막 상태 필터를 변경해 보세요.</span>
              </div>
            ) : (
              <div className={view === "grid" ? "board" : "media-list"}>
                {files.map(({ file, parts }) => {
                  const on = parts.every((part) => selected.has(part.path));
                  const title = file.title || file.name;
                  return (
                    <article
                      key={file.path}
                      className={on ? "mc on" : "mc"}
                    >
                      <button
                        type="button"
                        className="media-card-selection"
                        aria-pressed={on}
                        aria-label={`${title} 작업 선택`}
                        onClick={() => toggle(parts)}
                      >
                        {view === "list" && <span className={on ? "cb on" : "cb"} aria-hidden>{on && <Icon name="check" size={12} />}</span>}
                        <span className="pf">
                          {file.poster_path ? (
                            // eslint-disable-next-line @next/next/no-img-element
                            <img src={api.posterUrl(file.poster_path)} alt="" loading="lazy" />
                          ) : (
                            <span className="poster-fallback"><Icon name="captions" size={26} /><small>포스터 없음</small></span>
                          )}
                          <span className="selection-mark" aria-hidden>{on ? "선택됨" : "선택"}</span>
                        </span>
                        <span className="mb">
                          <strong className="mt" title={title}>{title}</strong>
                          <span className="ml" title={file.display_path ?? file.path}>
                            {file.display_path ?? file.display_name ?? file.name}
                          </span>
                          <span className="media-meta">
                            <span title={duration(file.duration_seconds)}>{duration(file.duration_seconds)}</span>
                            {file.nfo_release_date ? <span title={`NFO 출시일 ${file.nfo_release_date}`}>출시 {file.nfo_release_date}</span> : null}
                            {file.actors.length ? <span title={file.actors.join(", ")}>{file.actors.slice(0, 2).join(" · ")}</span> : null}
                          </span>
                        </span>
                      </button>
                      {file.parts ? (
                        <MultipartStatus parts={parts} total={file.parts.length} />
                      ) : <PartStatus part={file} />}
                    </article>
                  );
                })}
              </div>
            )}
          </div>
        </section>
      </div>
    </>
  );
}
