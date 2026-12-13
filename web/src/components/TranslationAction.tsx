"use client";

import { useState } from "react";
import { OpenRouterProviderSelect } from "@/components/OpenRouterRouting";
import { Icon } from "@/components/Icon";
import type { ExternalModelProfile, ExternalModelSelection } from "@/lib/api";

export function configuredModels(profiles: ExternalModelProfile[] = []) {
  return profiles.flatMap(({ configured, provider, selected_model: model, upstream_provider, zdr }) => {
    if (!configured || !model) return [];
    const label = [provider, model, upstream_provider, zdr && "ZDR"].filter(Boolean).join(" · ");
    return [{ key: `${provider}:${model}`, label, provider, model, upstream_provider, zdr }];
  });
}

interface TranslationActionProps {
  stage: "draft" | "review";
  models: ReturnType<typeof configuredModels>;
  count?: number;
  busy: boolean;
  promptId: string;
  onStart: (model?: ExternalModelSelection) => void;
}

export function TranslationAction({ stage, models, count, busy, promptId, onStart }: TranslationActionProps) {
  const [key, setKey] = useState("");
  const [pin, setPin] = useState("");
  const selected = models.find((item) => item.key === key);
  const unavailable = Boolean(key && !selected);
  const label = stage === "draft" ? "1차 번역" : "2차 번역";
  const output = stage === "draft"
    ? "완료 시 영상 옆의 .ko.srt와 .ko.ass를 생성하거나 교체합니다."
    : "1차 자막을 .ko.draft.srt와 .ko.draft.ass에 백업한 뒤 2차 자막으로 교체합니다.";
  const disabledReason = !promptId ? "번역 프롬프트를 선택하세요."
    : unavailable ? "사용 가능한 모델을 다시 선택하세요." : "";

  return (
    <span className="btns translation-action" role="group" aria-label={label}>
      {(models.length > 0 || unavailable) && (
        <select
          className="ctl sm job-translation-prompt"
          aria-label={`${label} 모델`}
          value={key}
          disabled={busy}
          onChange={(event) => { setKey(event.target.value); setPin(""); }}
        >
          <option value="">{label} · 번역 서버 자동 배정</option>
          {unavailable && <option disabled value={key}>이전 모델 사용 불가 · 다시 선택하세요</option>}
          {models.map((item) => (
            <option key={item.key} value={item.key}>{item.label}</option>
          ))}
        </select>
      )}
      {selected?.provider === "openrouter" && (
        <OpenRouterProviderSelect
          key={JSON.stringify([selected.model, selected.zdr, selected.upstream_provider])}
          model={selected.model} value={pin} onChange={setPin} disabled={busy} zdr={!!selected.zdr}
          placeholder={`기본 설정 · ${selected.upstream_provider ?? "자동 배정"}${selected.zdr ? " · ZDR" : ""}`}
        />
      )}
      <button
        type="button"
        className={count === undefined ? "btn" : "btn sec sm"}
        disabled={busy || !!disabledReason}
        title={disabledReason || output}
        onClick={() => onStart(selected ? {
          provider: selected.provider, model: selected.model,
          ...(selected.provider === "openrouter" && pin ? { upstream_provider: pin } : {}),
        } : undefined)}
      >
        <Icon name="play" size={14} />{label}{count === undefined ? "" : ` ${count}`}
      </button>
      {count === undefined && <small className="translation-output">{output}</small>}
    </span>
  );
}
