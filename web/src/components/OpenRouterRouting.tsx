"use client";

import { useEffect, useState } from "react";
import { api, type ExternalModelProfile, type OpenRouterEndpoint, type OpenRouterRouting } from "@/lib/api";

const pending = new Map<string, ReturnType<typeof api.openRouterProviders>>();

function listProviders(model: string) {
  const active = pending.get(model);
  if (active) return active;
  const request = api.openRouterProviders(model).finally(() => pending.delete(model));
  pending.set(model, request);
  return request;
}

function describe(row: OpenRouterEndpoint) {
  const policy = row.safety_retention ? "안전 목적 보관"
    : row.zdr === null ? "ZDR 미확인" : row.zdr ? "ZDR" : "ZDR 미지원";
  return `${row.name} · ${row.tag} · ${policy}`;
}

export function OpenRouterProviderSelect({
  model, value, zdr, disabled, required, placeholder, onChange,
}: {
  model: string;
  value: string;
  zdr: boolean;
  disabled: boolean;
  required?: boolean;
  placeholder?: string;
  onChange: (value: string) => void;
}) {
  const [result, setResult] = useState<{ model: string; items: OpenRouterEndpoint[]; error?: string }>();
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    if (!model) return;
    let current = true;
    listProviders(model).then(
      (data) => { if (current) setResult(data); },
      (error: unknown) => {
        if (current) setResult({ model, items: [], error: error instanceof Error ? error.message : String(error) });
      },
    );
    return () => { current = false; };
  }, [model, attempt]);

  const loaded = result?.model === model ? result : undefined;
  const items = loaded?.items ?? [];
  const options = zdr ? items.filter((item) => item.zdr && !item.safety_retention) : items;
  const missing = value && !options.some((item) => item.tag === value);
  const unknown = items.some((item) => item.zdr === null);
  return (
    <span className="provider-select">
      <span className="provider-controls">
        <select
          aria-label="OpenRouter 추론 제공 업체" className="ctl" value={value} required={required}
          disabled={disabled || !model} onChange={(event) => onChange(event.target.value)}
        >
          <option value="">{placeholder ?? (required ? "제공 업체 선택" : "자동 배정")}</option>
          {missing && <option value={value} disabled>{value} · {loaded ? "목록 확인 필요" : "저장됨"}</option>}
          {options.map((item) => <option value={item.tag} key={item.tag}>{describe(item)}</option>)}
        </select>
        {model && <button
          type="button" className="btn sm sec" disabled={disabled || !loaded}
          onClick={() => { setResult(undefined); setAttempt((n) => n + 1); }}
        >{loaded ? "다시 조회" : "조회 중"}</button>}
      </span>
      {loaded?.error ? <small role="alert">{loaded.error}</small>
        : unknown ? <small role="status">ZDR 지원 목록을 확인할 수 없습니다. 저장된 ZDR 조건은 유지됩니다.</small>
        : loaded && missing ? <small role="alert">현재 조건에 맞는 업체를 다시 선택하세요.</small>
        : loaded && !options.length ? <small role="status">조건에 맞는 제공 업체가 없습니다.</small>
        : null}
    </span>
  );
}

export function OpenRouterRoutingSettings({ profile, busy, onSave }: {
  profile: ExternalModelProfile;
  busy: boolean;
  onSave: (value: OpenRouterRouting) => void;
}) {
  const [pin, setPin] = useState(profile.upstream_provider ?? "");
  const [zdr, setZdr] = useState(Boolean(profile.zdr));
  const unchanged = pin === (profile.upstream_provider ?? "") && zdr === Boolean(profile.zdr);
  return (
    <fieldset className="openrouter-routing" disabled={busy}>
      <legend>OpenRouter 요청 설정</legend>
      <label className="translation-toggle">
        <input type="checkbox" checked={zdr} onChange={(event) => setZdr(event.target.checked)} />
        ZDR 요청 적용
      </label>
      <small>OpenRouter 번역, 검토, 프롬프트 생성에 적용합니다. 안전 목적 보관까지 제외하려면{" "}
        <a href="https://openrouter.ai/settings/privacy" target="_blank" rel="noopener noreferrer">계정 개인정보 설정</a>에서 ZDR only를 선택하세요.
      </small>
      <span className="lb">현재 모델의 기본 제공 업체</span>
      <OpenRouterProviderSelect
        model={profile.selected_model} value={pin} zdr={zdr} disabled={busy} onChange={setPin}
      />
      <small>고정하면 다른 업체로 전환하지 않습니다. 모델을 바꾸면 업체 고정만 해제됩니다.</small>
      <div className="btns">
        <button type="button" className="btn sec sm" disabled={busy || unchanged}
          onClick={() => onSave({ model: profile.selected_model, upstream_provider: pin || null, zdr })}>
          요청 설정 저장
        </button>
        <small aria-live="polite">{unchanged ? `저장됨 · ${zdr ? "ZDR 켜짐" : "ZDR 꺼짐"}` : "저장 전"}</small>
      </div>
    </fieldset>
  );
}
