"use client";

import Link from "next/link";
import { useCallback, useEffect, useRef, useState } from "react";
import { OpenRouterProviderSelect } from "@/components/OpenRouterRouting";
import { Icon } from "@/components/Icon";
import { api, type ExternalModelProfile, type ExternalModelProvider, type TranscriptReview, type TranscriptReviewSettings } from "@/lib/api";
import { useLiveQuery } from "@/lib/useLiveQuery";

const STATUS: Record<TranscriptReview["status"], string> = {
  queued: "검토 대기", running: "외부 LLM 검토 중", waiting_audio: "우선 재탐지 대기·처리 중",
  completed: "검토 완료", failed: "검토 실패",
};
const KIND = { join: "텍스트 통합", speaker: "화자 변경", text: "원문 수정", timing: "시간 확인" };

function timecode(seconds: number): string {
  const milliseconds = Math.max(0, Math.round(seconds * 1000));
  const hours = Math.floor(milliseconds / 3600000);
  const minutes = Math.floor(milliseconds / 60000) % 60;
  const wholeSeconds = Math.floor(milliseconds / 1000) % 60;
  return `${hours ? `${String(hours).padStart(2, "0")}:` : ""}${String(minutes).padStart(2, "0")}:${String(wholeSeconds).padStart(2, "0")}.${String(milliseconds % 1000).padStart(3, "0")}`;
}

export function TranscriptReviewPanel({ jobId, profiles, settings, onApplied, onSeek }: {
  jobId: string;
  profiles: ExternalModelProfile[];
  settings?: TranscriptReviewSettings;
  onApplied: () => Promise<void>;
  onSeek: (seconds: number) => void;
}) {
  const fetchReview = useCallback(() => api.transcriptReview(jobId), [jobId]);
  const query = useLiveQuery(fetchReview, 5000);
  const review = query.data?.review;
  const [modelKey, setModelKey] = useState("");
  const [upstream, setUpstream] = useState<string | null>(null);
  const [autoApply, setAutoApply] = useState(true);
  const [selected, setSelected] = useState<string[]>([]);
  const [filter, setFilter] = useState<"pending" | "applied" | "all">("pending");
  const [audioConfirmed, setAudioConfirmed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [kindFilter, setKindFilter] = useState<"all" | keyof typeof KIND>("all");
  const appliedSignature = review ? `${review.id}:${review.applied_ids.join(",")}` : "";
  const previousApplied = useRef("");
  useEffect(() => {
    if (previousApplied.current && previousApplied.current !== appliedSignature) void onApplied();
    previousApplied.current = appliedSignature;
  }, [appliedSignature, onApplied]);
  const models = profiles.filter((profile) => profile.configured && profile.status === "ready").flatMap((profile) => {
    const available = profile.models.length ? profile.models : profile.selected_model ? [profile.selected_model] : [];
    return available.map((model) => ({ provider: profile.provider, model, key: `${profile.provider}\u0000${model}` }));
  });
  const savedKey = settings ? `${settings.provider}\u0000${settings.model}` : "";
  const effectiveKey = models.some((model) => model.key === modelKey)
    ? modelKey : models.some((model) => model.key === savedKey) ? savedKey : models.length === 1 ? models[0]!.key : "";
  const [provider, model] = effectiveKey.split("\u0000");
  const zdr = !!profiles.find((profile) => profile.provider === "openrouter")?.zdr;
  const effectiveUpstream = upstream ?? (effectiveKey === savedKey ? settings?.upstream_provider ?? "" : "");
  const active = !!review && ["queued", "running", "waiting_audio"].includes(review.status);
  const pending = review?.proposals.filter((proposal) => !review.applied_ids.includes(proposal.id)) ?? [];
  const statusFiltered = review?.proposals.filter((proposal) => filter === "all"
    || (filter === "applied" ? review.applied_ids.includes(proposal.id) : !review.applied_ids.includes(proposal.id))) ?? [];
  const visible = statusFiltered.filter((proposal) => kindFilter === "all" || proposal.kind === kindFilter);
  const applicable = review?.proposals.filter((proposal) => (
    proposal.kind !== "timing" && !review.applied_ids.includes(proposal.id)
  )) ?? [];
  const effectiveSelected = applicable.filter((proposal) => selected.includes(proposal.id));
  const needsConfirmation = effectiveSelected.some((proposal) => proposal.needs_audio);
  const selectable = visible.filter((proposal) => proposal.kind !== "timing" && !review?.applied_ids.includes(proposal.id));
  const canApply = review?.status === "completed" && !review.stale;
  const act = async (task: () => Promise<unknown>) => {
    setBusy(true);
    setError(null);
    try {
      await task();
      await query.refresh();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setBusy(false);
    }
  };

  const startForm = <form className="transcript-review-form" onSubmit={(event) => {
        event.preventDefault();
        void act(async () => {
          await api.createTranscriptReview(jobId, {
            provider: provider as ExternalModelProvider, model: model!,
            ...(provider === "openrouter" ? { upstream_provider: effectiveUpstream.trim() } : {}),
            auto_apply_safe: autoApply,
          });
          setSelected([]);
          setFilter("pending");
          setKindFilter("all");
          setAudioConfirmed(false);
        });
      }}>
        <label className="f"><span className="lb">외부 검토 모델</span>
          <select className="ctl" value={effectiveKey} required disabled={busy || active} onChange={(event) => {
            setModelKey(event.target.value);
            setUpstream(null);
          }}>
            <option value="">모델 선택</option>
            {models.map((item) => <option key={item.key} value={item.key}>{item.provider} · {item.model}</option>)}
          </select>
        </label>
        {provider === "openrouter" && <div className="f"><span className="lb">OpenRouter 제공 업체{zdr ? " · ZDR" : ""}</span>
          <OpenRouterProviderSelect model={model ?? ""} value={effectiveUpstream}
            required disabled={busy || active} zdr={zdr} onChange={setUpstream} />
        </div>}
        <label className="transcript-review-check transcript-review-form-option"><input type="checkbox" checked={autoApply} disabled={busy || active} onChange={(event) => setAutoApply(event.target.checked)} /> 병합·화자 수정 자동 반영</label>
        <div className="btns transcript-review-form-option"><button className="btn" disabled={busy || active || !model || (provider === "openrouter" && !effectiveUpstream.trim())}><Icon name="play" size={14} />{busy ? "처리 중…" : "전사 검토 시작"}</button>
          <Link className="text-link" href="/settings#transcript-review-settings-title">자동 검토 설정<Icon name="chevron_right" size={14} /></Link>
        </div>
        {!models.length && <p className="transcript-review-hint transcript-review-form-option">설정에서 외부 모델을 등록하고 연결을 확인하세요.</p>}
      </form>;

  return <section className="card transcript-review-panel" aria-labelledby="transcript-review-title">
    <div className="card-head"><div>
      <h2 id="transcript-review-title">전사 오탐 검토</h2>
      <span className="sub">분리된 단어와 화자 오류를 검토하고 수정 내용을 확인합니다.</span>
    </div>
      {review && <span className={`b ${review.status === "failed" ? "bad" : review.status === "completed" ? "ok" : "run"}`} role="status">{STATUS[review.status]}</span>}
    </div>
    <div className="transcript-review-body">
      {query.status === "loading" && !query.data && <p className="transcript-review-hint" role="status">검토 내역을 불러오는 중…</p>}
      {(error || query.error) && <p className="notice error" role="alert">{error || query.error}</p>}
      {review && <>
        <div className="transcript-review-overview">
          <div className="transcript-review-progress">
            <div><strong>{review.automatic ? "자동 검토" : "전사 검토"}</strong><span>{review.total_batches ? `${review.completed_batches} / ${review.total_batches} 배치` : "검토할 의심 구간 없음"}</span></div>
            {review.total_batches > 0 && <progress value={review.completed_batches} max={review.total_batches} aria-label="전사 검토 배치 진행률" />}
            <p className="transcript-review-hint">{review.provider} · {review.model}{review.upstream_provider ? ` · ${review.upstream_provider}` : ""}</p>
          </div>
          <dl className="transcript-review-counts">
            <div><dt>검토 구간</dt><dd>{review.candidate_segments}</dd></div>
            <div><dt>반영 완료</dt><dd>{review.applied_ids.length}</dd></div>
            <div><dt>미반영 항목</dt><dd>{pending.length}</dd></div>
          </dl>
        </div>
        {review.stale && <p className="notice error" role="alert">검토 후 전사가 변경됐습니다. 아래에서 현재 전사로 새 검토를 시작하세요.</p>}
        {(review.error || review.status === "failed") && <div className="transcript-review-error">
          <p className="notice error" role="alert">{review.error || "전사 검토 중 오류가 발생했습니다."}</p>
          {review.status === "failed" && !review.stale && <button type="button" className="btn sec" disabled={busy} onClick={() => void act(() => api.resumeTranscriptReview(jobId, review.id))}><Icon name="refresh" size={14} />{busy ? "처리 중…" : "중단된 배치부터 재시도"}</button>}
        </div>}
        {review.audio_jobs.map((audio) => <p key={audio.job_id}>
          <Link href={`/jobs/${audio.job_id}`}>음성 재탐지 {audio.job_id.slice(0, 8)}</Link> · {audio.status === "queued" ? "일반 전사보다 우선 처리" : audio.status === "reviewed" ? "재탐지 결과 검토 완료" : "실패"}
          {audio.error ? ` · ${audio.error}` : ""}
        </p>)}
        {!review.proposals.length && <div className="empty-state compact" role="status">
          <strong>{review.status === "completed" ? "수정이 필요한 구간이 없습니다." : review.status === "failed" ? "검토가 중단됐습니다." : "전사 내용을 검토하고 있습니다."}</strong>
          <span>{review.status === "completed" ? "검토한 구간에서 수정 제안이 나오지 않았습니다." : review.status === "failed" ? "오류를 확인한 뒤 중단된 배치부터 재시도할 수 있습니다." : "병합·화자 수정 자동 반영을 켰다면 검토가 끝난 뒤 반영합니다."}</span>
        </div>}
        {review.proposals.length > 0 && <>
          <div className="transcript-review-filters" role="group" aria-label="반영 상태">
            <span className="transcript-review-filter-label" aria-hidden="true">반영 상태</span>
            {([
              ["pending", "미반영", pending.length],
              ["applied", "반영 완료", review.applied_ids.length],
              ["all", "전체", review.proposals.length],
            ] as const).map(([value, label, count]) => <button key={value} type="button" disabled={busy} aria-pressed={filter === value} onClick={() => {
              setFilter(value);
              setSelected([]);
              setAudioConfirmed(false);
            }}>{label}<span>{count}</span></button>)}
          </div>
          <div className="transcript-review-filters" role="group" aria-label="수정 유형">
            <span className="transcript-review-filter-label" aria-hidden="true">수정 유형</span>
            {(["all", "join", "speaker", "text", "timing"] as const).map((kind) => <button key={kind} type="button" disabled={busy} aria-pressed={kindFilter === kind} onClick={() => {
              setKindFilter(kind);
              setSelected([]);
              setAudioConfirmed(false);
            }}>{kind === "all" ? "전체 유형" : KIND[kind]}<span>{kind === "all" ? statusFiltered.length : statusFiltered.filter((proposal) => proposal.kind === kind).length}</span></button>)}
          </div>
          {active && <p className="transcript-review-hint">검토가 끝나면 수정안을 반영할 수 있습니다.{review.auto_apply_safe ? " 병합·화자 수정은 자동 반영됩니다." : ""}</p>}
          {canApply && selectable.length > 0 && <label className="transcript-review-check">
            <input type="checkbox" checked={selectable.every((proposal) => selected.includes(proposal.id))} disabled={busy} onChange={(event) => {
              const ids = selectable.map((proposal) => proposal.id);
              setSelected((previous) => event.target.checked ? [...new Set([...previous, ...ids])] : previous.filter((id) => !ids.includes(id)));
              setAudioConfirmed(false);
            }} />이 목록 전체 선택
          </label>}
          {!visible.length && <div className="empty-state compact"><strong>{kindFilter !== "all" ? "선택한 조건에 맞는 수정안이 없습니다." : filter === "pending" ? "미반영 항목이 없습니다." : "반영된 수정안이 없습니다."}</strong><span>반영 상태나 수정 유형을 바꿔 확인하세요.</span></div>}
          <div className="transcript-review-proposals" role="region" aria-label="전사 수정안 목록" tabIndex={visible.length ? 0 : undefined}>
            {visible.map((proposal) => {
              const applied = review.applied_ids.includes(proposal.id);
              const queued = review.audio_jobs.some((audio) => audio.proposal_id === proposal.id && audio.status !== "failed");
              return <article key={proposal.id} className="transcript-review-proposal">
                <div className="transcript-review-proposal-head">
                  <label className="transcript-review-check">{!applied && proposal.kind !== "timing" && <input type="checkbox" aria-label={`${timecode(proposal.start)} ${KIND[proposal.kind]} 선택`} checked={effectiveSelected.some((item) => item.id === proposal.id)} disabled={busy || !canApply} onChange={(event) => {
                  setSelected((previous) => event.target.checked ? [...previous, proposal.id] : previous.filter((id) => id !== proposal.id));
                  setAudioConfirmed(false);
                }} />}<strong>{KIND[proposal.kind]}</strong></label>
                  <span className={`b ${applied ? "ok" : proposal.needs_audio ? "hold" : "wait"}`}>{applied ? "반영 완료" : proposal.needs_audio ? "음성 확인 필요" : "반영 대기"}</span>
                </div>
                <div className="transcript-review-comparison">
                  <div><span className="transcript-review-caption">기존 전사{proposal.source_ids.length > 1 ? ` · ${proposal.source_ids.length}개 구간` : ""}</span>
                    <p lang="ja">{proposal.source_text}</p><small>화자 {[...new Set(proposal.source_speakers)].join(" · ")}</small>
                  </div>
                  <div className="transcript-review-suggestion"><span className="transcript-review-caption">{proposal.kind === "timing" ? "확인할 내용" : "수정 제안"}</span>
                    {proposal.kind === "timing" ? <p>음성을 들으며 구간의 시작·종료 시간을 확인하세요.</p> : <>
                      <p lang="ja">{proposal.suggested_text || proposal.source_text}</p>
                      <small>화자 {proposal.suggested_speaker || (proposal.kind === "join" ? proposal.source_speakers[0] : [...new Set(proposal.source_speakers)].join(" · "))}</small>
                    </>}
                  </div>
                </div>
                <p className="transcript-review-reason">{proposal.reason}</p>
                <div className="btns">
                  <button type="button" className="btn sec sm transcript-review-play" onClick={() => onSeek(Math.max(0, proposal.start - 1))}><Icon name="play" size={14} />{timecode(proposal.start)}–{timecode(proposal.end)} 재생</button>
                  {proposal.needs_audio && !applied && <button type="button" className="btn sec sm" disabled={busy || queued || review.stale || !["completed", "waiting_audio"].includes(review.status)} onClick={() => void act(() => api.queueTranscriptReviewAudio(jobId, review.id, proposal.id))}>이 구간 우선 재탐지</button>}
                </div>
                <details className="transcript-review-ids"><summary>세그먼트 ID 보기</summary><code>{proposal.source_ids.join(", ")}</code></details>
              </article>;
            })}
          </div>
          {effectiveSelected.length > 0 && <div className="transcript-review-apply">
            {needsConfirmation && <label className="transcript-review-check"><input type="checkbox" checked={audioConfirmed} disabled={busy} onChange={(event) => setAudioConfirmed(event.target.checked)} /> 선택한 구간의 음성을 듣고 수정 내용을 확인했습니다.</label>}
            <div className="btns"><button type="button" className="btn" disabled={busy || !canApply || (needsConfirmation && !audioConfirmed)} onClick={() => void act(async () => {
            await api.applyTranscriptReview(jobId, review.id, effectiveSelected.map((proposal) => proposal.id), audioConfirmed);
            setSelected([]);
            setAudioConfirmed(false);
            await onApplied();
          })}><Icon name="check" size={14} />{busy ? "처리 중…" : `선택한 ${effectiveSelected.length}개 반영`}</button></div>
          </div>}
        </>}
      </>}
      {query.data && !active && (review ? <details className="transcript-review-start" key={review.id}>
        <summary>새 검토 실행</summary>{startForm}
      </details> : <>
        <p className="transcript-review-hint">아직 검토 내역이 없습니다. 설정에 저장한 모델로 검토를 시작할 수 있습니다.</p>
        {startForm}
      </>)}
    </div>
  </section>;
}
