"use client";

import Link from "next/link";
import { useCallback, useMemo, useState } from "react";
import { Freshness } from "@/components/Freshness";
import { Icon } from "@/components/Icon";
import { LoadingOverlay } from "@/components/LoadingOverlay";
import { api, type GpuDevice, type PipelineJob } from "@/lib/api";
import {
  STATE_LABEL,
  asJobState,
  canResumeTranslation,
  canRetryJob,
  reasonLabel,
  type JobState,
} from "@/lib/domain";
import { clock, duration, fileName, parentPath, percent } from "@/lib/format";
import { jobStageLabel } from "@/lib/jobPresentation";
import { useLiveQuery } from "@/lib/useLiveQuery";

const DASHBOARD_INTERVAL_MS = 5000;
const COMPLETED_PHASE_QUERY = [
  "phase=draft_translation",
  "phase=review_translation",
  "phase=external_review",
].join("&");
const INTERRUPTED_STATES: readonly {
  state: Extract<JobState, "paused" | "blocked" | "stopped" | "failed">;
  description: string;
}[] = [
  { state: "paused", description: "재개를 기다리는 번역 작업" },
  { state: "blocked", description: "외부 조건으로 중단된 작업" },
  { state: "stopped", description: "사용자가 정지한 작업" },
  { state: "failed", description: "오류로 실패한 작업" },
];

const BADGE_CLASS: Record<JobState, string> = {
  running: "b run dot",
  waiting: "b wait dot",
  paused: "b hold dot",
  blocked: "b hold dot",
  stopped: "b hold dot",
  failed: "b bad dot",
  done: "b ok dot",
};

function jobPercent(job: PipelineJob): number | null {
  if (job.phase === "transcription") {
    return percent(job.chunks_completed, Math.max(job.chunks_created, job.chunks_total_estimate));
  }
  if (["translation", "draft_translation", "review_translation", "external_review"].includes(job.phase)) {
    return percent(job.translation_chunks_completed, job.translation_chunks_total);
  }
  return null;
}

function gpuErrorLabel(code?: string): string {
  const labels: Record<string, string> = {
    connection_error: "Prometheus 연결 실패",
    timeout: "Prometheus 응답 시간 초과",
    http_error: "Prometheus HTTP 오류",
    invalid_response: "Prometheus 응답 형식 오류",
    no_dcgm_metrics: "DCGM 메트릭 없음",
  };
  return labels[code ?? ""] ?? "GPU 메트릭 수집 실패";
}

function epochTime(value?: number | null): string {
  if (!value) return "기록 없음";
  return clock(value);
}

function dependencyLabel(value: string): string {
  const labels: Record<string, string> = {
    ready: "정상",
    closed: "정상",
    available: "정상",
    ok: "정상",
    checking: "확인 중",
    unknown: "확인 필요",
    unavailable: "연결 불가",
    open: "요청 차단",
    half_open: "복구 확인 중",
    disabled: "사용 안 함",
  };
  return labels[value] ?? value;
}

function gpuMemory(device: GpuDevice): {
  percent: number | null;
  percentLabel: string;
  detail: string;
} {
  const usedGib = device.memory_used_gib
    ?? (device.memory_used_mib == null ? null : device.memory_used_mib / 1024);
  const totalGib = device.memory_total_gib
    ?? (device.memory_total_mib == null ? null : device.memory_total_mib / 1024);
  const calculatedPercent = usedGib != null && totalGib != null && totalGib > 0
    ? Math.max(0, Math.min(100, (usedGib / totalGib) * 100))
    : null;
  const memoryPercent = device.memory_percent ?? calculatedPercent;
  const percentLabel = memoryPercent == null
    ? "—"
    : memoryPercent > 0 && memoryPercent < 1
      ? "<1"
      : memoryPercent.toFixed(0);
  if (usedGib == null || totalGib == null) {
    return { percent: memoryPercent, percentLabel, detail: "사용량 확인 불가" };
  }
  const used = usedGib < 0.1
    ? `${Math.round(usedGib * 1024)} MiB`
    : `${usedGib.toFixed(1)} GiB`;
  return {
    percent: memoryPercent,
    percentLabel,
    detail: `${used} / ${totalGib.toFixed(1)} GiB`,
  };
}

function completedModel(job: PipelineJob): { backend: string; revision: string | null } {
  const backend = job.completion_summary?.transcription_backend
    ?? String(job.options?.backend ?? "기본");
  const revision = job.completion_summary?.transcription_model_revision ?? null;
  return {
    backend,
    revision: revision && revision !== backend ? revision : null,
  };
}

function completedPrompt(job: PipelineJob): { name: string; version: string } {
  const name = job.completion_summary?.translation_prompt_name ?? "JAV";
  const revision = job.completion_summary?.translation_prompt_version;
  return {
    name,
    version: revision == null ? "[기존]" : `[v${revision}]`,
  };
}

function runningStageOrder(job: PipelineJob): number {
  if (job.phase === "transcription") return 0;
  if (job.phase === "draft_translation" || job.operation === "draft_translate") return 1;
  if (job.phase === "review_translation" || job.operation === "review_translate") return 2;
  if (job.phase === "external_review" || job.operation === "external_review") return 3;
  return 4;
}

export default function DashboardPage() {
  const fetcher = useCallback(() => api.dashboard(), []);
  const { data, status, error, updatedAt, refreshing, refresh } = useLiveQuery(fetcher, DASHBOARD_INTERVAL_MS);
  const transcribers = useLiveQuery(useCallback(() => api.transcribers(), []), 60000);
  const [actingId, setActingId] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [ollamaOpen, setOllamaOpen] = useState(false);
  const [ollamaModels, setOllamaModels] = useState<string[]>([]);
  const [ollamaBusy, setOllamaBusy] = useState(false);
  const [ollamaError, setOllamaError] = useState<string | null>(null);
  const [ollamaMessage, setOllamaMessage] = useState<string | null>(null);

  const active = data?.active_jobs ?? data?.recent_jobs ?? [];
  const running = active.filter((job) => job.state === "running").sort((a, b) => (
    runningStageOrder(a) - runningStageOrder(b)
    || a.created_at.localeCompare(b.created_at)
    || a.id.localeCompare(b.id)
  ));
  const waiting = active.filter((job) => job.state === "waiting");
  const completed = data?.recent_completed ?? (data?.recent_jobs ?? []).filter((job) => job.status === "completed");
  const counts = data?.state_counts ?? {};
  const completionCounts = data?.completion_counts ?? {
    audio: 0,
    transcription: 0,
    subtitle: 0,
  };
  const visibleCompleted = completed.slice(0, 10);
  const gpu = data?.gpu ?? null;
  const runtimeNames = useMemo(
    () => new Map((transcribers.data?.items ?? []).map((transcriber) => [transcriber.id, transcriber.name])),
    [transcribers.data?.items],
  );
  const runtimeLabel = (job: PipelineJob): string | null => job.transcriber_id
    ? runtimeNames.get(job.transcriber_id) ?? job.transcriber_id
    : null;

  const act = async (id: string, task: () => Promise<unknown>) => {
    setActingId(id);
    setActionError(null);
    try {
      await task();
      await refresh();
    } catch (reason) {
      setActionError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setActingId(null);
    }
  };

  const toggleOllamaModels = async () => {
    if (ollamaOpen) {
      setOllamaOpen(false);
      return;
    }
    setOllamaOpen(true);
    setOllamaBusy(true);
    setOllamaError(null);
    setOllamaMessage(null);
    try {
      setOllamaModels((await api.loadedOllamaModels()).models);
    } catch (reason) {
      setOllamaError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setOllamaBusy(false);
    }
  };

  const unloadOllamaModel = async (model: string) => {
    setOllamaBusy(true);
    setOllamaError(null);
    setOllamaMessage(null);
    try {
      const result = await api.unloadOllamaModel(model);
      setOllamaModels(result.models);
      setOllamaMessage(result.unloaded ? `${model} 언로드 완료` : `${model}이 다시 로드되었습니다.`);
      await refresh();
    } catch (reason) {
      setOllamaError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setOllamaBusy(false);
    }
  };

  return (
    <>
      <LoadingOverlay
        active={refreshing || transcribers.refreshing || actingId != null}
        message={actingId != null ? "작업 요청을 처리하는 중입니다" : "운영 현황을 불러오는 중입니다"}
      />
      <header className="topbar">
        <h1>대시보드</h1>
        <span className="topbar-spacer" />
        <Freshness status={status} updatedAt={updatedAt} error={error} refreshing={refreshing} />
        <button type="button" className="btn sec" disabled={refreshing} onClick={() => void refresh()}>
          <Icon name="refresh" size={14} />새로고침
        </button>
        <Link className="btn" href="/media"><Icon name="play" size={14} />새 작업</Link>
      </header>

      <div className="content dashboard-content">
        {!data && status === "error" ? (
          <section className="card">
            <div className="empty-state">
              <strong>대시보드에 연결할 수 없습니다</strong>
              <span>{error ?? "Backend 연결을 확인하세요."}</span>
              <button type="button" className="btn sec" onClick={() => void refresh()}><Icon name="refresh" size={14} />다시 시도</button>
            </div>
          </section>
        ) : null}

        <section className="summary-grid" aria-label="작업 상태 요약" hidden={!data}>
          <Link href="/jobs?state=running" className="summary-card running">
            <span>진행 중</span><strong>{counts.running ?? 0}</strong>
          </Link>
          <Link href="/jobs?state=waiting" className="summary-card waiting">
            <span>대기</span><strong>{counts.waiting ?? 0}</strong>
          </Link>
          {INTERRUPTED_STATES.map(({ state: interruptedState, description }) => (
            <Link
              href={`/jobs?state=${interruptedState}`}
              className={interruptedState === "failed" ? "summary-card attention" : "summary-card hold"}
              title={description}
              key={interruptedState}
            >
              <span>{STATE_LABEL[interruptedState]}</span>
              <strong>{counts[interruptedState] ?? 0}</strong>
            </Link>
          ))}
          <Link href="/jobs?state=done&phase=transcription" className="summary-card complete">
            <span>전사 완료</span><strong>{completionCounts.transcription}</strong>
          </Link>
          <Link href={`/jobs?state=done&${COMPLETED_PHASE_QUERY}`} className="summary-card complete">
            <span>번역·검토 완료</span><strong>{completionCounts.subtitle}</strong>
          </Link>
        </section>

        {actionError ? <p className="notice error" role="alert">{actionError}</p> : null}

        <div className="dashboard-layout" hidden={!data}>
          <div className="dashboard-main">
            <section className="card" aria-labelledby="running-title">
              <div className="card-head"><h2 id="running-title">실행 중</h2><Link href="/jobs?state=running" className="text-link">전체 보기<Icon name="chevron_right" size={13} /></Link></div>
              <div className="card-body flush">
                {running.length === 0 ? <div className="empty-state compact"><strong>실행 중인 작업이 없습니다</strong><Link className="text-link" href="/jobs?state=done&phase=transcription">번역할 전사본 찾기<Icon name="chevron_right" size={13} /></Link></div> : (
                  <div className="job-list">
                    {running.map((job) => {
                      const pct = jobPercent(job);
                      return (
                        <Link href={`/jobs/${encodeURIComponent(job.id)}`} className="job-row" key={job.id}>
                          <span className="job-state-line running" />
                          <span className="t-name" title={job.source_rel}><b>{fileName(job.source_rel)}</b><span>{parentPath(job.source_rel)}</span></span>
                          <span className="b line">{jobStageLabel(job)}{job.phase === "transcription" && runtimeLabel(job) ? ` · ${runtimeLabel(job)}` : ""}</span>
                          <span className="job-progress"><progress max={100} value={pct ?? undefined} aria-label="작업 진행률" /><b>{pct == null ? "—" : `${pct}%`}</b></span>
                          <time className="m">{clock(job.updated_at)}</time>
                        </Link>
                      );
                    })}
                  </div>
                )}
              </div>
            </section>

            {INTERRUPTED_STATES.map(({ state: interruptedState, description }) => {
              const interruptedJobs = data?.state_samples?.[interruptedState]
                ?? active.filter((job) => job.state === interruptedState).slice(0, 3);
              const interruptedTotal = counts[interruptedState] ?? 0;
              if (!interruptedTotal && !interruptedJobs.length) return null;
              return (
                <section className="card attention-card" aria-labelledby={`${interruptedState}-title`} key={interruptedState}>
                  <div className="card-head">
                    <div>
                      <h2 id={`${interruptedState}-title`}>{STATE_LABEL[interruptedState]}</h2>
                      <span className="sub" title={`${description} · 최근 ${interruptedJobs.length}건 · 전체 ${interruptedTotal}건`}>
                        {description} · 최근 {interruptedJobs.length}건 · 전체 {interruptedTotal}건
                      </span>
                    </div>
                    <Link href={`/jobs?state=${interruptedState}`} className="text-link">전체 보기<Icon name="chevron_right" size={13} /></Link>
                  </div>
                  <div className="card-body flush">
                    {interruptedJobs.length === 0 ? (
                      <div className="empty-state compact"><strong>{STATE_LABEL[interruptedState]} 작업이 없습니다</strong></div>
                    ) : <div className="job-list">
                      {interruptedJobs.map((job) => {
                        const jobState = asJobState(job.state);
                        const reason = reasonLabel(job.reason_code) ?? job.error ?? "상세 사유 없음";
                        return (
                          <div className="job-row attention-row" key={job.id}>
                            <span className={`job-state-line ${interruptedState}`} />
                            <span className="t-name" title={job.source_rel}><b><Link href={`/jobs/${encodeURIComponent(job.id)}`}>{fileName(job.source_rel)}</Link></b><span>{jobStageLabel(job)} · {clock(job.updated_at)}</span></span>
                            <span className={jobState ? BADGE_CLASS[jobState] : "b"}>{jobState ? STATE_LABEL[jobState] : job.state}</span>
                            <span className="reason-text" title={reason}>{reason}</span>
                            <span className="btns">
                              {canResumeTranslation(jobState) ? <button type="button" className="btn sec sm" disabled={actingId != null} onClick={() => void act(job.id, () => api.resumeTranslation(job.id))}><Icon name="play" size={13} />재개</button> : null}
                              {canRetryJob(jobState) ? <button type="button" className="btn sec sm" disabled={actingId != null} onClick={() => void act(job.id, () => api.retryJob(job.id))}><Icon name="refresh" size={13} />재시도</button> : null}
                              {canRetryJob(jobState) ? <button type="button" className="btn dgr sm" disabled={actingId != null} onClick={() => {
                                if (!window.confirm(`${fileName(job.source_rel)} 기록을 삭제할까요?`)) return;
                                void act(job.id, () => api.deleteJob(job.id));
                              }}><Icon name="trash" size={13} />삭제</button> : null}
                            </span>
                          </div>
                        );
                      })}
                    </div>}
                  </div>
                </section>
              );
            })}

            <section className="card" aria-labelledby="completed-title">
              <div className="card-head"><div><h2 id="completed-title">최근 완료</h2><span className="sub" title={`최근 ${visibleCompleted.length}건 · 전체 ${completionCounts.subtitle}건`}>최근 {visibleCompleted.length}건 · 전체 {completionCounts.subtitle}건</span></div><Link href={`/jobs?state=done&${COMPLETED_PHASE_QUERY}`} className="text-link">전체 보기<Icon name="chevron_right" size={13} /></Link></div>
              <div className="card-body flush">
                {completed.length === 0 ? <div className="empty-state compact"><strong>자막이 완료된 작업이 없습니다</strong></div> : (
                  <div className="job-list">
                    {visibleCompleted.map((job) => {
                      const model = completedModel(job);
                      const prompt = completedPrompt(job);
                      const summary = job.completion_summary;
                      const startedAt = summary?.started_at ?? job.created_at;
                      const endedAt = summary?.ended_at ?? job.updated_at;
                      const timingDetail = `처리 ${duration(summary?.processing_seconds)}`;
                      return (
                        <Link
                          href={`/jobs/${encodeURIComponent(job.id)}`}
                          className="job-row completed-row"
                          key={job.id}
                          aria-label={[
                            fileName(job.source_rel),
                            jobStageLabel(job),
                            `전사 모델 ${model.backend}${model.revision ? ` ${model.revision}` : ""}`,
                            `번역 프롬프트 ${prompt.name} ${prompt.version}`,
                            `시작 ${clock(startedAt)}`,
                            `종료 ${clock(endedAt)}`,
                            timingDetail,
                            `작업 수정 ${clock(job.updated_at)}`,
                          ].join(", ")}
                        >
                          <span className="job-state-line complete" />
                          <span className="t-name" title={job.source_rel}><b>{fileName(job.source_rel)}</b><span>{parentPath(job.source_rel)}</span></span>
                          <span className="b line">{jobStageLabel(job)}</span>
                          <span className="completed-model"><small>전사 모델</small><strong>{model.backend}</strong>{model.revision ? <em title={model.revision}>{model.revision}</em> : null}</span>
                          <span className="completed-prompt"><small>번역 프롬프트</small><strong title={`${prompt.name} ${prompt.version}`}>{prompt.name} {prompt.version}</strong></span>
                          <span className="completed-timing">
                            <small>작업 시간</small>
                            <span className="completed-time-range"><time>{clock(startedAt)}</time><span aria-hidden>~</span><time>{clock(endedAt)}</time><strong>({timingDetail})</strong></span>
                          </span>
                          <span className="completed-updated"><small>작업 수정 시간</small><time>{clock(job.updated_at)}</time></span>
                        </Link>
                      );
                    })}
                  </div>
                )}
              </div>
            </section>

          </div>

          <aside className="dashboard-aside">
            <section className="card gpu-card" aria-labelledby="gpu-title">
              <div className="card-head">
                <div><h2 id="gpu-title">GPU</h2><span className="sub" title={gpu?.available ? "정상 수집" : gpu?.configured ? gpuErrorLabel(gpu.error_code) : "미설정"}>{gpu?.available ? "정상 수집" : gpu?.configured ? gpuErrorLabel(gpu.error_code) : "미설정"}</span></div>
                <span className={gpu?.available ? "b ok dot" : gpu?.stale ? "b wait dot" : "b bad dot"}>{gpu?.available ? "정상" : gpu?.stale ? "이전 값" : "수집 안 됨"}</span>
              </div>
              <div className="card-body">
                {!gpu?.configured ? (
                  <div className="empty-state compact"><strong>GPU 모니터링이 설정되지 않았습니다</strong><span>Backend에 Prometheus URL과 공유 네트워크를 설정하세요.</span></div>
                ) : gpu.devices.length ? gpu.devices.map((device, index) => {
                  const memory = gpuMemory(device);
                  return (
                    <div className="gpu-device" key={device.index ?? index}>
                      <div className="gpu-name"><strong>{device.display_name ?? `GPU ${device.index ?? index}`}</strong>{gpu.stale ? <span>마지막 정상값 {epochTime(gpu.last_success_at)}</span> : null}</div>
                      <div className="metric-grid">
                        <div className="metric primary"><span>사용률</span><strong>{device.utilization_percent?.toFixed(0) ?? "—"}<small>%</small></strong></div>
                        <button type="button" className="metric primary gpu-memory-action" aria-label={`GPU 메모리 사용량 ${memory.detail}. Ollama 모델 관리 열기`} aria-expanded={ollamaOpen} aria-controls="ollama-models" onClick={() => void toggleOllamaModels()}><span>VRAM 사용량 · Ollama 모델 관리</span><strong>{memory.percentLabel}<small>%</small></strong><span className="metric-detail">{memory.detail}</span><progress max={100} value={memory.percent ?? undefined} aria-label={`GPU 메모리 사용량 ${memory.detail}`} /></button>
                        <div className="metric"><span>온도</span><strong>{device.temperature_celsius?.toFixed(0) ?? "—"}<small>°C</small></strong></div>
                        <div className="metric"><span>전력</span><strong>{device.power_watts?.toFixed(0) ?? "—"}<small>W</small></strong></div>
                      </div>
                    </div>
                  );
                }) : (
                  <div className="empty-state compact">
                    <Icon name="alert_triangle" size={22} />
                    <strong>{gpuErrorLabel(gpu.error_code)}</strong>
                    <span>{gpu.error || "Prometheus와 DCGM Exporter 연결을 확인하세요."}</span>
                    <button type="button" className="btn sec sm" onClick={() => void refresh()}><Icon name="refresh" size={13} />다시 확인</button>
                  </div>
                )}
                {ollamaOpen ? (
                  <div className="ollama-models" id="ollama-models" aria-live="polite">
                    <div className="ollama-models-head"><strong>로드된 Ollama 모델</strong><button type="button" className="btn sec sm" disabled={ollamaBusy} onClick={() => void toggleOllamaModels()}>닫기</button></div>
                    {ollamaBusy ? <span>모델 상태 확인 중…</span> : null}
                    {ollamaError ? <span className="field-error" role="alert">{ollamaError}</span> : null}
                    {ollamaMessage ? <span>{ollamaMessage}</span> : null}
                    {!ollamaBusy && !ollamaError && ollamaModels.length === 0 ? <span>로드된 모델이 없습니다.</span> : null}
                    {ollamaModels.map((model) => <div className="ollama-model" key={model}><span>{model}</span><button type="button" className="btn sec sm" disabled={ollamaBusy} onClick={() => void unloadOllamaModel(model)}>언로드</button></div>)}
                  </div>
                ) : null}
              </div>
            </section>

            <section className="card" aria-labelledby="dependency-title">
              <div className="card-head"><h2 id="dependency-title">서비스 상태</h2></div>
              <div className="card-body service-list">
                {Object.entries(data?.dependencies ?? {}).map(([name, dependency]) => {
                  const value = typeof dependency === "string"
                    ? dependency
                    : String(dependency.state ?? "unknown");
                  const detail = typeof dependency === "string"
                    ? ""
                    : String(dependency.detail ?? "");
                  const healthy = ["ready", "closed", "available", "ok"].includes(value);
                  const failed = ["unavailable", "open"].includes(value);
                  return <div className="service-row" key={name}><span>{name === "transcription" ? "전사 서비스" : "번역 서비스"}</span><span className={healthy ? "b ok dot" : failed ? "b bad dot" : "b wait dot"} title={detail}>{dependencyLabel(value)}</span></div>;
                })}
              </div>
            </section>

            <section className="card" aria-labelledby="queue-title">
              <div className="card-head"><h2 id="queue-title">대기열</h2><span className="sub" title={`${counts.waiting ?? 0}건`}>{counts.waiting ?? 0}건</span></div>
              <div className="card-body flush">
                {waiting.length === 0 ? <div className="empty-state compact"><strong>대기 작업이 없습니다</strong></div> : (
                  <div className="queue-list">
                    {waiting.slice(0, 8).map((job) => (
                      <Link href={`/jobs/${encodeURIComponent(job.id)}`} key={job.id}><span className="t-name" title={job.source_rel}><b>{fileName(job.source_rel)}</b><span>{jobStageLabel(job)}</span></span><Icon name="chevron_right" size={14} /></Link>
                    ))}
                  </div>
                )}
              </div>
            </section>
          </aside>
        </div>
      </div>
    </>
  );
}
