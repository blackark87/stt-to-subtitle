# Tech: Transcriber Control Plane and Prompt Improvement

## Architecture

- Backend가 Transcriber endpoint에 기존 `/readyz` 및 `/v1/transcriptions`
  protocol로 WAV를 전송한다. Transcriber는 NAS나 Backend 경로를 읽지 않는다.
- main Compose는 Web/Backend만 실행하고 Transcriber는 별도 Compose와
  cache volume으로 독립 배포한다.
- Transcriber와 translation endpoint는 `resource_group_id`를 공유하며
  Backend scheduler가 group capacity를 통합 예약한다.
- Backend named volume은 SQLite·JSON·SRT·ASS를, `TRANSCRIPTION_AUDIO_PATH`
  bind는 재사용 가능한 WAV만 저장한다.
- 선택적 Ollama VRAM guard는 Backend가 소유한다. 독립 Transcriber나 별도
  sidecar에 guard 책임을 두지 않으며, `hybrid`와 `whisperjav` dispatch에만
  적용한다.

## Data and APIs

- Runtime endpoint 저장·API·UI 명칭은 Transcriber로 마이그레이션한다.
  과거 endpoint ID와 job metadata는 보존한다.
- `translation_feedback`은 category/revision/stage, source/manual generation,
  source/model/edited text, context, 포함 상태와 supersession을 저장한다.
- `prompt_improvement_runs`는 base revision, deterministic train/holdout IDs,
  endpoint/model, proposed prompt, 평가 결과, 상태와 activated revision을
  저장한다.
- 피드백 목록/포함 변경과 개선 작업 생성/조회/취소/승인/거절 API를
  `/api/v1/settings` 아래 제공한다.
- 개선 작업은 기존 review translation routing과 resource capacity를 사용한다.
  최소 20개 cue·3개 job, 최대 200개, job 단위 80/20 split을 적용한다.
- 승인 시 구조 검증과 stale-base 검증 후 선택한 단계 prompt만 바꾼 새
  `prompt_revision`을 생성한다.

## Compatibility and Safety

- `operation=compare`, `/api/v1/comparisons*`와 비교 UI만 제거하고 기존
  comparison metadata 및 artifact는 삭제하지 않는다.
- 과거 comparison job을 일반 목록에서 테스트 작업으로 조회 가능하게 한다.
- WhisperJAV worker/options/requirements/vendor/build target은 동결한다.
- prompt 생성·평가 payload와 결과에 endpoint credential을 기록하지 않는다.
- guard는 base URL과 정확한 모델명이 모두 설정된 경우에만 활성화한다.
  활성화되지 않은 공개 기본 구성은 기존 dispatch 경로를 그대로 사용한다.
- guard는 설정된 모델 이름과 정확히 일치하는 Ollama process만 언로드하며
  embedding·intent 등 다른 모델은 변경하지 않는다.
- 전사 전에는 설정된 전체 drain deadline까지 일시적인 Ollama API 실패를
  재시도한다. 전사 중 `/api/ps` 실패 또는 대상 모델 재등장은 즉시 원격
  전사를 취소하고 fail-closed 처리한다.
- 6.0.0의 control-plane 변경 위에 선택적 VRAM 보호와 대기 상태를 추가하므로
  버전은 6.1.0으로 올린다.

## Verification

- DB migration/backup/integrity 및 기존 행·artifact hash 보존 테스트.
- Hybrid 보존성, 허용 backend, Transcriber CRUD/probe/dispatch/cancel 테스트.
- resource group capacity를 전사·번역 작업이 함께 준수하는 동시성 테스트.
- cue/JSON 편집 피드백, 반복 수정, 제외, split, idempotent retry, stale 승인,
  revision 활성화/rollback 테스트.
- Next.js typecheck/lint/build, Compose config와 전체 unittest 실행.
- guard 비활성 기본값, 정확 일치 언로드, drain 재시도·취소, 전사 중
  재등장·상태 조회 실패, lease·번역 barrier 해제 테스트.
