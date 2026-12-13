import type { MediaFile, MediaPart } from "./api";

export const stageFilters = {
  all: "전체",
  idle: "미전사",
  transcribed: "전사만 완료",
  draft_translation: "1차 번역 완료",
  review_translation: "2차 번역 완료",
  external_review: "외부 검토 완료",
  active: "진행·대기",
  interrupted: "정지·중단·실패",
};

export const subtitleFilters = {
  all: "전체",
  published: "게시 완료",
  missing: "자막 누락",
  unpublished: "미게시 결과 있음",
  none: "자막 없음",
  system: "시스템 자막",
  external: "외부 자막",
  untracked: "출처 미확인",
};

export function filterKey<T extends Record<string, string>>(options: T, key: string | null) {
  return key && Object.hasOwn(options, key) ? key as keyof T & string : "all";
}

function currentStage(part: MediaPart): string {
  const translation = part.translation_stages.at(-1);
  const state = translation?.state ?? part.latest_transcription_job_state;
  if (!state) return "idle";
  if (state === "done") return translation?.phase ?? "transcribed";
  return state === "waiting" || state === "running" ? "active" : "interrupted";
}

function matchesSubtitle(part: MediaPart, filter: keyof typeof subtitleFilters): boolean {
  switch (filter) {
    case "all": return true;
    case "published":
    case "missing": return part.publication_status === filter;
    case "unpublished": return Boolean(part.unpublished_job_id);
    case "none": return part.publication_status === "none"
      && !part.has_subtitle && !part.has_external_subtitle && !part.unpublished_job_id;
    case "system": return part.has_system_subtitle;
    case "external": return part.has_external_subtitle;
    case "untracked": return part.has_untracked_subtitle;
  }
}

export function matchingParts(
  file: MediaFile,
  stage: keyof typeof stageFilters,
  subtitle: keyof typeof subtitleFilters,
): MediaPart[] {
  const parts = file.parts ? file.parts : [file];
  return parts.filter((part) =>
    (stage === "all" || currentStage(part) === stage) && matchesSubtitle(part, subtitle)
  );
}
