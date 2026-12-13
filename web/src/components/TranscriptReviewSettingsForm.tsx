"use client";

import { useState } from "react";
import { OpenRouterProviderSelect } from "@/components/OpenRouterRouting";
import { api, type ExternalModelProfile, type ExternalModelProvider, type TranscriptReviewSettings } from "@/lib/api";

export function TranscriptReviewSettingsForm({ settings, profiles, onSaved }: {
  settings: TranscriptReviewSettings;
  profiles: ExternalModelProfile[];
  onSaved: () => Promise<void>;
}) {
  const [form, setForm] = useState(settings);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const available = profiles.filter((profile) => profile.configured && profile.status === "ready");
  const selected = available.find((profile) => profile.provider === form.provider);
  const models = selected?.models ?? [];

  return <section className="card" aria-labelledby="transcript-review-settings-title">
    <div className="card-head"><div>
      <h2 id="transcript-review-settings-title">전사 후 자동 LLM 검토</h2>
      <p className="sub">새 전사의 오탐을 검토해 병합과 화자 수정을 자동 반영합니다. 1차 번역은 시작할 때의 전사본을 사용하며 이후 수정은 새 번역에만 반영됩니다.</p>
    </div></div>
    <form className="transcript-review-body" onSubmit={(event) => {
      event.preventDefault();
      setBusy(true);
      setMessage(null);
      void (async () => {
        try {
          await api.updateTranscriptReviewSettings(form);
          setMessage("저장했습니다. 새로 등록하는 전사 작업부터 적용합니다.");
          await onSaved();
        } catch (reason) {
          setMessage(reason instanceof Error ? reason.message : String(reason));
        } finally {
          setBusy(false);
        }
      })();
    }}>
      <label><input type="checkbox" checked={form.enabled} disabled={busy} onChange={(event) => setForm({ ...form, enabled: event.target.checked })} /> 전사 완료 후 외부 LLM 자동 검토 사용</label>
      <label className="f"><span className="lb">외부 모델 제공자</span>
        <select className="ctl" value={form.provider} disabled={busy} onChange={(event) => {
          const provider = event.target.value as ExternalModelProvider;
          setForm({ ...form, provider, model: available.find((profile) => profile.provider === provider)?.selected_model ?? "", upstream_provider: null });
        }}>
          {!available.some((profile) => profile.provider === form.provider) && <option value={form.provider}>{form.provider} · 연결 설정 필요</option>}
          {available.map((profile) => <option key={profile.provider} value={profile.provider}>{profile.provider}</option>)}
        </select>
      </label>
      <label className="f"><span className="lb">검토 모델</span>
        <select className="ctl" value={form.model} required={form.enabled} disabled={busy} onChange={(event) => setForm({ ...form, model: event.target.value, upstream_provider: null })}>
          <option value="">모델 선택</option>
          {form.model && !models.includes(form.model) && <option value={form.model}>{form.model} · 목록 확인 필요</option>}
          {models.map((model) => <option key={model} value={model}>{model}</option>)}
        </select>
      </label>
      {form.provider === "openrouter" && <div className="f">
        <span className="lb">전사 검토 제공 업체{selected?.zdr ? " · ZDR" : ""}</span>
        <OpenRouterProviderSelect model={form.model} value={form.upstream_provider ?? ""}
          required={form.enabled} disabled={busy || !selected} zdr={!!selected?.zdr}
          onChange={(value) => setForm({ ...form, upstream_provider: value || null })} />
        <small>전사 검토의 모든 배치에 같은 업체를 사용합니다.</small>
      </div>}
      <p className="m">병합한 문장은 첫 시작부터 마지막 종료까지 한 줄로 남기고 뒤쪽 구간은 제거합니다. 원본은 이력으로 보존하며 음성을 겹쳐 말한 구간은 유지합니다. 음성 재전사는 자동으로 요청하지 않습니다.</p>
      <div className="btns"><button className="btn" disabled={busy}>{busy ? "저장 중…" : "자동 검토 설정 저장"}</button></div>
      {message && <p role="status">{message}</p>}
    </form>
  </section>;
}
