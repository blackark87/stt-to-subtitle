# 전사에서 자막 게시까지

[처음 실행](../README.md#처음-실행) · [설정과 운영](configuration.md) · [서비스 구성도](../service-split-plan.md)

웹에서 한 작품을 처리할 때는 **전사 → 1차 번역 → 2차 번역**을 순서대로 요청합니다.
각 단계가 끝나면 결과를 확인하고 다음 단계를 시작합니다. 전사 후 오탐 검토는
설정으로 자동화할 수 있고, 2차 번역 후 외부 검토는 선택 사항입니다.

[미디어 상태](#미디어에서-작업과-게시-상태-확인하기) · [파일 교체 조건](#언제-파일이-바뀌는가) · [작업과 버전](#작업과-버전의-관계) ·
[API 예시](#api로-같은-흐름-실행하기) · [검토 기능](#세-가지-검토-기능) ·
[복구](#진행-확인과-복구) · [코드와 테스트](#코드에서-확인할-위치)

## 한 작품 처리하기

1. **설정**에서 선택할 전사 모델 서버의 준비 상태를 확인합니다. 1차와 2차는 각각
   번역 서버를 활성화하거나 [외부 모델](configuration.md#외부-모델-api-키)을 등록합니다. **번역 프롬프트**에서
   사용할 카테고리와 버전을 확인합니다.
2. **미디어**에서 파일을 선택하고 전사 모델을 고른 뒤 **…건 전사 시작**을 누릅니다.
   기본 모델은 Hybrid입니다. 여러 파트가 한 항목으로 표시돼도 파일별로 작업이 생깁니다.
3. **작업 목록**에서 **완료한 단계 → 전사 완료**로 찾고 상세에서 원문과 화자를 확인합니다.
   전사 오탐 검토의 수정본을 사용하려면 수정 반영 후 1차를 요청합니다.
4. 프롬프트와 모델을 선택하고 **1차 번역**을 요청합니다. 1차 자막이 영상 옆에 자동으로 저장됩니다.
   1차 작업에서 **2차 번역**에 사용할 모델을 선택하고 실행합니다. 2차가 완료되면 원본 옆의 한국어 자막이 바뀝니다.
5. 필요하면 완료된 2차에서 **외부 검토** 모델과 자막 교체 여부를 고릅니다. 미리보기나 타임라인으로
   검수한 뒤 특정 자막 버전을 게시하려면 **자막 파일 생성**을 누릅니다.

예를 들어 `series/episode01.mkv`를 처리하면 같은 폴더에 `episode01.ko.srt`와
`episode01.ko.ass`가 생깁니다. **기존 자막을 유지해야 하는 테스트는 별도 미디어
사본에서 진행하세요.** 독립 번역 작업은 덮어쓰기를 허용하며 `is_test` 표시는
게시를 막지 않습니다.

### 미디어에서 작업과 게시 상태 확인하기

기본 **목록**에서 제목 옆의 전사·번역·게시 상태를 눌러 작업 상세로 이동합니다.
**포스터** 보기로 전환해도 선택한 파일은 유지됩니다. 작업 상세에서 단계 이름을 누르면
같은 영상의 다른 작업으로 이동합니다. 설정 상단의 바로가기로 서버·모델·프롬프트 관리 항목을 찾을 수 있습니다.

미디어 탭이 보이는 동안 현재 폴더나 검색 결과를 15초마다 다시 조회합니다.
탭으로 돌아오거나 **새로고침**을 눌러도 갱신합니다. 조회는 추론 서버가 꺼져 있어도
가능하며 전사·번역을 시작하거나 파일을 쓰지 않습니다.

- **현재 작업 단계**는 가장 최근 일반 전사와 연결된 작업을 기준으로 합니다.
  **전사만 완료**로 1차를 요청할 대상을, **1차 번역 완료**로 2차를 요청할 대상을
  찾습니다. 진행·대기 중이거나 실패한 작업은 해당 상태로 찾습니다.
  비교·테스트·구간 재탐지는 일반 전사 이력에서 제외합니다.
- **자막 상태**는 게시 기록과 원본 옆의 `.ko.srt`, `.ko.ass` 파일을 대조합니다.
  파일의 존재 여부를 확인하며 내용의 일치 여부나 번역 품질까지 검사하지 않습니다.
- 여러 파트가 묶인 항목은 펼쳐서 각 파일의 상태를 확인합니다. 두 필터를 동시에
  적용하면 같은 파트가 두 조건을 모두 만족해야 합니다. 전사를 요청하면 선택한
  항목에서 필터에 맞는 파일만 요청에 포함되고, 이미 작업이나 자막이 있어
  등록할 수 없는 파일은 제외됩니다.

| 자막 상태 | 판정과 사용 방법 |
| --- | --- |
| 게시 완료 | 게시 이력이 있고 두 파일이 모두 있습니다. 상태를 누르면 게시한 작업을 엽니다. |
| 자막 누락 | 게시 이력이 있지만 한쪽 또는 양쪽 파일이 없습니다. **ASS 누락**처럼 표시된 형식을 누르고 작업 상세에서 게시할 버전을 확인합니다. **자막 파일 생성**은 두 파일을 함께 교체합니다. |
| 미게시 결과 있음 | 현재 작업의 완료 결과나 새 편집본이 게시본과 다릅니다. 예를 들어 2차를 게시한 뒤 외부 검토 결과를 따로 보관하면 **게시 완료**와 **미게시 결과**가 함께 보입니다. |
| 자막 없음 | 게시 이력, 미게시 결과, 한국어 자막, 외부 자막이 모두 없습니다. |
| 시스템 자막 | 게시 이력이 있고 한국어 자막이 하나 이상 있습니다. 누락된 형식이 있을 수 있습니다. |
| 외부 자막 | `episode01.srt` 등 별도로 발견한 자막입니다. 한국어 게시 파일의 누락을 채우지 않습니다. |
| 출처 미확인 | 원본 옆에 한국어 자막이 있으나 게시 이력을 찾을 수 없습니다. |

`GET /api/v1/media`는 파일마다 `translation_stages`, `publication_status`,
`publication_job_id`, `unpublished_job_id`, `localized_subtitle_formats`,
`missing_subtitle_formats`를 반환합니다. 여러 파트는 `parts` 배열에서 개별 상태를
읽습니다. 구버전 작업은 완료 기록에 원본 옆의 실제 출력 경로가 남아 있으면 게시
이력으로 인정합니다. 이전 버전에서 작업 디렉터리에만 저장된 1차 결과는 미게시로 표시합니다.

### 언제 파일이 바뀌는가

| 요청 | 입력과 저장 결과 | 원본 옆 한국어 자막 |
| --- | --- | --- |
| 추출 `extract` | 미디어 → 재사용 가능한 WAV | 유지 |
| 전사 `transcribe` | WAV → 전사 원문 버전 | 유지 |
| 전사 오탐 검토 | 의심 구간 검토 보고서, 반영 시 전사 새 버전 | 유지 |
| 1차 `draft_translate` | 완료 전사 → 번역과 SRT·ASS | **자동 게시** |
| 2차 `review_translate` | 완료된 1차 번역 → 교정 번역과 SRT·ASS | **1차 백업 후 교체** |
| 외부 검토 `external_review` | 2차 결과와 해당 1차 결과를 비교해 새 번역 생성 | `replace_subtitles=true`일 때만 자동 게시 |
| 번역 한 문장 또는 타임라인 저장 | 수동 편집본과 새 내부 자막 버전 | 유지 |
| 자막 파일 생성 | 완료 작업의 선택한 자막 버전 | **두 파일 교체** |

**JSON 직접 수정은 게시 동작이 다릅니다.** `PUT /api/v1/jobs/{job_id}/artifacts/{kind}`는
`transcript` 또는 `translation`의 JSON 문자열을 `content`로 받습니다(최대 20 MiB).
저장 후 전사와 번역 파일이 모두 있으면 자막을 다시 렌더링하고 게시를 시도합니다.
미게시 상태로 검수하려면 문장 또는 타임라인 편집을 사용하세요.

## 작업과 버전의 관계

```mermaid
flowchart TD
    M[미디어] --> W[FFmpeg 추출 또는 WAV 재사용]
    W --> T[전사 작업]
    T --> R[현재 전사 버전]
    T -->|선택| Q[외부 LLM 오탐 검토]
    Q -->|수정 반영 시 새 버전| R
    R -->|사용자 요청| D[1차 번역 작업]
    D -->|사용자 요청| V[2차 번역 작업]
    D -->|자동 게시| P[미디어 옆 SRT와 ASS]
    V -->|1차 백업 후 교체| P
    V -->|사용자 요청| E[외부 검토 작업]
    D -.->|2차에 사용한 초벌 번역| E
    E -->|교체 선택| P
    D --> I[작업별 내부 자막 이력]
    V --> I
    E --> I
    I -->|버전 선택 후 게시| P
```

- **영상 옆 자막**은 1차 완료 시 `파일명.ko.srt`와 `파일명.ko.ass`로 생성하거나 교체합니다.
  2차 번역은 직접 시작합니다. 2차 자막 두 파일이 준비되면 입력으로 고정한 1차 자막 버전을
  `파일명.ko.draft.srt`와 `파일명.ko.draft.ass`에 복사하고 해시를 확인한 뒤 기본 자막을 교체합니다.
  백업에 실패하면 교체를 중단합니다. 2차를 다시 게시해도 같은 1차 버전을 사용합니다.
  자막 없이 번역만 가져온 작업에는 백업할 파일이 없습니다. 백업은 영상당 한 쌍이며 이전 버전은 작업 이력에 남습니다.
- **작업 ID**는 전사, 1차, 2차, 외부 검토마다 새로 발급합니다. `pipeline_parent_job_id`로 이전 작업을 연결합니다.
  목록은 연결된 작업을 묶어 대표 작업의 현재 단계와 상태를 보여줍니다. 상세 응답의
  `workflow_jobs`는 대표 경로, `workflow_history_jobs`는 그 밖의 이력입니다.
- **전사 버전(revision)**은 특정 원문·화자·시각의 기록입니다. 후속 작업은 선택 시점의
  전사 파일을 복사하고 `input_transcript_revision_id`로 입력 출처를 남깁니다.
- **번역 버전(generation)**은 해당 전사, 프롬프트 버전, 모델 설정에 연결됩니다.
  2차는 `input_translation_generation_id`로 1차 입력을 고정합니다. 외부 검토는
  2차 버전과 그때 사용한 1차 버전 두 개를 참조합니다.
- 같은 부모와 같은 입력 버전으로 같은 후속 단계를 다시 생성하면 거절합니다.
  기존 작업을 재시도하거나 완료 작업에서 재번역합니다. 원문 또는 1차를 수정했다면
  새 입력 버전으로 후속 작업을 만들 수 있습니다. 이전 작업의 입력은 그대로 유지됩니다.
- **자막 버전**은 한 번 렌더링한 SRT·ASS 쌍입니다. 같은 미디어에 여러 이력이 있어도
  미디어 폴더에는 마지막으로 게시한 한 쌍만 보입니다.

## API로 같은 흐름 실행하기

아래 경로는 Web 주소 뒤에 붙입니다. Web의 [Next.js 라우트](../web/src/app/api/v1/%5B...path%5D/route.ts)가
`/api/v1/*` 요청과 스트리밍 응답을 Backend에 전달합니다.
`GET /api/v1/capabilities`로 지원 작업과 전사 방식·외부 제공자를, `GET /api/v1/media?folder=series`로
실제 상대 경로를, `GET /api/v1/settings/prompt-categories`로 프롬프트 ID를 확인합니다.

아래 예시는 기본 카테고리 `variety`와 단계별 번역 서버를 사용합니다. 각 POST의
응답에서 `items[0].id`를 받아 **해당 단계가 완료된 뒤** 다음 요청의 예시 ID를
교체합니다. 목록 행의 대표 ID와 전사 작업 ID가 다를 수 있습니다.

**① 전사 등록** · `POST /api/v1/jobs`

```json
{
  "source_rels": ["series/episode01.mkv"],
  "operation": "transcribe",
  "options": {"backend": "hybrid", "audio_stream": 0}
}
```

`GET /api/v1/jobs/{job_id}`의 `job.status`가 `transcription_completed`인지
확인합니다. 전사 오탐 검토 상태는 `GET /api/v1/jobs/{job_id}/transcript-reviews/latest`에서
별도로 확인할 수 있습니다.

**② 1차 번역** · `POST /api/v1/jobs/actions/draft-translate`

```json
{"job_ids": ["TRANSCRIPTION_JOB_ID"], "prompt_category_id": "variety"}
```

**③ 2차 번역과 게시** · `POST /api/v1/jobs/actions/review-translate`

```json
{"job_ids": ["DRAFT_JOB_ID"], "prompt_category_id": "variety"}
```

1차와 2차는 각각 `job.status=completed`까지 기다립니다. 위 예시는 해당 단계의 번역 서버를 자동 배정합니다.
②·③과 호환 경로 `/api/v1/jobs/actions/translate`의 모델 선택 방법은 같습니다.

| 사용하려는 모델 | 요청 본문에 추가할 필드 |
| --- | --- |
| 단계별 번역 서버 | 추가 필드 없음 |
| Venice AI | `"provider": "venice", "model": "등록한 모델 ID"` |
| OpenRouter | `"provider": "openrouter", "model": "등록한 모델 ID"`와 선택 사항인 `"upstream_provider": "제공자 slug"` |

다른 영상에서 1차가 진행 중이어도 완료된 1차 결과로 2차를 시작할 수 있습니다.
OpenRouter는 [모델별 기본 업체와 ZDR](configuration.md#openrouter-제공-업체와-zdr)을 따릅니다.
작업에 `upstream_provider`를 명시하면 해당 작업에만 지정한 업체를 사용합니다.
각 단계에서 외부 모델을 선택할 때만 해당 제공자의 저장된 인증 상태와 모델 목록을 확인합니다.
②에서 Venice AI를 선택하고 ③을 위 예시 그대로 보내면 2차는 `review` 서버로 실행됩니다.
모델 선택으로 작업 종류, 프롬프트, 게시 규칙은 바뀌지 않습니다. `replace_subtitles`는 ④에서만 받습니다.

**④ 선택적 외부 검토** · `POST /api/v1/jobs/actions/external-review`

```json
{
  "job_ids": ["REVIEW_JOB_ID"],
  "provider": "openrouter",
  "model": "REGISTERED_MODEL_ID",
  "replace_subtitles": false
}
```

`provider`는 `openrouter` 또는 `venice`입니다. `model`은 해당 제공자의
[설정에서 선택한 모델 ID](configuration.md#외부-모델-api-키)로 바꿉니다.
외부 검토는 전용 검토 지침을 사용하므로 `prompt_category_id`를 보내면 HTTP 422가 반환됩니다.
`replace_subtitles` 기본값인 `false`는 검토 결과를
내부에 보관합니다. 나중에 게시하려면 `GET /api/v1/jobs/{job_id}/subtitle-generations`로
해당 작업의 자막 버전을 찾고 `POST /api/v1/jobs/{job_id}/subtitle-generations/publish`에
`{"generation_id":"SUBTITLE_GENERATION_ID"}`를 보냅니다. 번역 버전 ID와 구분하세요.

### 1차 번역의 시작 조건

완료된 전사본과 프롬프트, 사용할 모델이 필요합니다. 기본 설정에서는 `draft` 그룹만 확인합니다.
외부 모델을 명시하면 해당 제공자의 설정만 확인합니다. 어느 경우에도 2차 서버나
외부 검토 결과를 요구하지 않습니다. 별도의 번역 검토는 ④를 직접 요청할 때만 실행합니다.

**전사 후 자동 LLM 검토**의 기본값은 꺼짐입니다. 켜면 등록한 전사 작업에
`job.options.automatic_transcript_review`를 저장하고 전사 직후 검토를 시작합니다.

- 검토가 진행 중이거나 실패해도 ①에서 완료한 전사본으로 ②를 시작할 수 있습니다.
- ②를 요청하면 현재 전사 버전을 새 작업에 복사합니다. 이후 수정한 원문을 번역하려면
  전사 작업에서 새 1차를 요청합니다. 이전 작업의 입력과 결과는 그대로 남습니다.
- 과거에 등록된 일괄 `full` 작업은 한 작업 안에서 전사본을 수정하고 번역하므로
  등록 당시 켜 둔 자동 검토가 끝날 때까지 기다립니다.

### 등록 제한과 호환 경로

- `POST /api/v1/jobs`는 기본 `transcribe`와 추출 전용 `extract`를 받습니다.
  `full`, `translate`, `draft_translate`, `review_translate`, `external_review`는 여기서
  HTTP 409를 반환합니다. 호환 경로 `/api/v1/jobs/actions/translate`도
  `draft_only`나 `review_existing` 한 단계만 지원합니다.
- `source_rels`와 `folder_rels`를 합쳐 폴더를 재귀 탐색하고 중복 경로를 제거합니다.
  기본 상한은 5,000개입니다. 일부 제외 시 `created`와 `skipped`를 확인합니다.
  등록 가능한 파일이 없으면 HTTP 400과 `detail`을 반환합니다.
- 최신 작업이 미완료이면 기존 작업부터 확인합니다. `force_overwrite=true`는
  이미 완료된 단계와 기존 `.ko.srt`·`.ko.ass` 검사만 건너뜁니다.
  일반 외부 자막 `episode01.vtt`, `episode01.srt`, `episode01.ass`는 별도로 탐색합니다.
- 파일 목록은 [미디어 설정](../src/stt_to_subtitle/backend_config.py)의 확장자와
  제외 규칙을 사용합니다. `-trailer.mp4`는 숨기고 `-pt1`, `-pt2` 같은 파트는 묶습니다.
  경로 단축 표기는 화면에만 적용됩니다. 요청에는 원래 상대 경로를 사용하세요.

## 내부 처리와 검증

### 추출과 전사

[스케줄러](../src/stt_to_subtitle/orchestrator.py)는 약 1초마다 작업을 배정합니다.
오디오 추출, 원격 전사, 번역, 자막 렌더링이 별도 실행 풀을 사용하므로 한 작품의
렌더링 중에 다음 작품을 추출할 수 있습니다. 렌더링은 한 번에 한 작업입니다.

1. [오디오 추출](../src/stt_to_subtitle/audio.py)은 FFmpeg로 선택 트랙을
   16 kHz, 모노, 16비트 PCM WAV로 변환합니다. 추출 단계에서는 원본 상대 경로,
   원본 SHA-256, 추출 옵션 해시가 일치하고 WAV 해시도 유효한 버전을 재사용합니다.
   별도로 최신 작업이 추출 전용 완료 건이면 그 작업 ID에서 전사를 이어갑니다.
   이때 WAV가 남아 있으면 이전 트랙과 구간을 유지하고 없으면 다시 추출합니다.
2. Backend는 요청 모델을 지원하는 준비된 서버에 WAV를 업로드합니다.
   [STTAPIClient](../src/stt_to_subtitle/service_clients.py)는
   `POST /v1/transcriptions`에 multipart `audio`와 JSON 문자열 `options`,
   `Idempotency-Key: pipeline-{job_id}`를 보냅니다. 원격 ID를 저장하고
   `/events`의 SSE로 진행을 추적하며 완료 시 `/result`를 가져옵니다.
   Transcriber는 원본 미디어 폴더에 접근할 필요가 없습니다.
3. [Transcriber](../src/stt_to_subtitle/runtime_api.py)는 자체 SQLite 큐에서
   한 번에 한 작업을 실행합니다. 같은 키를 다시 받으면 기존 작업을 반환합니다.
   실패 또는 취소된 건은 저장한 WAV가 있으면 다시 대기열에 넣습니다.
   **새 음성에는 새 키를 사용하세요.**

이후 처리 방식은 선택한 전사 모델에 따라 달라집니다.

- **Hybrid**는 WhisperX 단어 정렬 → 가능한 경우 stable-ts 재분할 → 화자 정리와
   구조적 이상 탐지 → OWSM 누락 점검 → 의심 구간의 Kotoba 재전사 순서입니다.
   의심 구간이 없으면 Kotoba를 생략합니다. [결합 로직](../src/stt_to_subtitle/hybrid_stt.py)은
   WhisperX 구간을 보존하고 검증을 통과한 Kotoba 구간을 추가하므로 중복 발화를 검수합니다.
- **WhisperJAV**는 [전용 워커](../src/stt_to_subtitle/whisperjav_worker.py)에서
   Anime Whisper와 Qwen 결과를 결합해 강제 정렬하고, WhisperX 환경의
   [화자 워커](../src/stt_to_subtitle/speaker_worker.py)에서 화자를 배정합니다.
   [내장 코드의 범위와 고정 버전](../src/stt_to_subtitle/vendor/whisperjav/VENDOR.md)을 참고하세요.

모델의 상대 시각 오류는 전사 정규화 과정에서 보정합니다. 이후 Backend가
`start_seconds`를 각 구간의 시작과 끝에 더해 원본 기준 초 단위로 저장합니다.
예를 들어 90초부터 추출한 WAV의 2.5초 발화는 원본 92.5초입니다.
[전사 계약](../src/stt_to_subtitle/contracts.py)은 `schema_version=1`, 고유한
`id`, 비어 있지 않은 `text`, `0 ≤ start ≤ end`를 요구합니다. 길이 0인 구간은
검토 대상이 될 수 있습니다. 번역 단계에서는 이 시각을 다시 이동하지 않습니다.

### 전사 결과에 남는 진단 정보

자동 전사본 JSON에서 다음 항목을 확인할 수 있습니다. 이 정보만으로 실제 발화와
원문이 일치하는지 확정할 수는 없습니다.

| 전사 방식 | 필드 | 해석 |
| --- | --- | --- |
| WhisperJAV | `quality.ensemble_status` | `degraded`이면 두 번째 전사 결과를 결합하지 못해 첫 번째 결과를 사용했습니다. 작업 전체에 해당합니다. |
| WhisperJAV | `words[].timestamp_fallback` | `true`이면 단어별 정렬을 얻지 못해 해당 자막의 시작과 끝을 사용했습니다. 짧아서 정렬을 건너뛴 경우도 포함합니다. |
| Hybrid | `quality.hybrid.primary_issues`, `quality.hybrid.decisions` | 최초 탐지 사유와 후속 처리 결과입니다. `outcome`이 `needs_review_`로 시작하면 보완이 보류된 구간입니다. `augmented_with_kotoba`는 Kotoba 결과를 추가한 구간입니다. |
| 공통 | `quality.short_spans`, `quality.overlap_duplicates` | 0.5초 미만 구간과 겹치는 유사 문장에 관한 진단입니다. 짧은 반응과 여러 화자의 동시 발화도 포함될 수 있습니다. |

부분 전사에서는 **시각 기준**이 다릅니다. Backend는 `segments`에 원본 시작 위치를
더하고, `words`와 `quality`의 진단 시각은 추출한 WAV 기준으로 보존합니다.
원본 영상에서 진단 위치를 찾을 때는 `source.offset_seconds`를 진단 시각에 한 번 더합니다.
원본 기준인 `segments`에는 다시 더하지 않습니다.

[전사 오탐 검토의 구간 선택](../src/stt_to_subtitle/transcript_review.py)은 현재
길이 0인 구간, 일부 짧은 발성을 제외한 0.2초 이하 조각, 인접한 동일 화자 사이에
다른 화자가 0.5초 이하로 끼어든 경우를 찾습니다. 위의 정렬 실패나 Hybrid의
미해결 표시만으로 외부 검토 요청이 생성되지는 않습니다.

### 세 가지 검토 기능

| 기능 | 시작 조건 | 결과 |
| --- | --- | --- |
| 전사 오탐 검토 | 전사 직후 자동 또는 작업 상세에서 직접 요청 | 일본어 원문의 병합·화자·텍스트·시간 제안 |
| 외부 검토 | 완료한 2차 작업에서 직접 요청 | 1차와 2차를 비교한 새 한국어 번역 작업 |
| 외부 자막 검증 | 같은 이름의 기존 외부 자막과 생성 자막이 모두 있을 때 API로 요청 | 시간·텍스트 비교 지표와 선택적 LLM 평가 |

자동 전사 검토는 등록 시 `automatic_transcript_review`에 선택값을 저장합니다.
[검토 작업](../src/stt_to_subtitle/transcript_review_tasks.py)은 배치마다 진행을 저장하며
실패하면 남은 배치부터 재개할 수 있습니다. 자동 반영 대상은 화자 수정과 시간상
겹치지 않으며 전체 길이가 양수인 연속 구간의 병합입니다. 병합 시 첫 ID를 유지합니다.
텍스트 치환은 음성을 확인하고, 시각은 직접 편집합니다. **이 구간 우선 재탐지**는
앞뒤 1.5초를 포함해 최대 60초의 별도 전사 작업을 만들고, 기존 실행을 중단하지
않습니다. 이 결과는 전체 원문이나 다음 1차 번역의 입력으로 쓰지 않습니다.

전사 검토 API의 기준 경로는 `/api/v1/jobs/{job_id}/transcript-reviews`입니다.
직접 POST할 때 `auto_apply_safe` 기본값은 `false`이고, 화면의 **병합·화자 수정 자동 반영**
체크박스 초기값은 켜짐입니다. `GET …/latest`에서 `stale=true`이면 원문이 변경된
상태이므로 다시 검토합니다. 실패 시 `POST …/{review_id}/resume`, 재탐지는
`POST …/{review_id}/audio`, 선택 반영은 `POST …/{review_id}/apply`를 사용합니다.

외부 자막 검증은 `POST /api/v1/jobs/{job_id}/validate-external-subtitle`로 실행합니다.
외부 파일 우선순위는 VTT → SRT → ASS입니다. 이어서 같은 경로의 `/llm`에 POST하면
`PUT /api/v1/settings/subtitle-validator`로 구성한 `openai_compatible` 모델이 평가합니다.
두 요청 모두 자막 파일을 교체하지 않습니다.

### 번역과 렌더링

- 번역 요청은 원문을 배치로 나눠 주변 문맥과 함께 보냅니다. [응답 처리](../src/stt_to_subtitle/service_clients.py)는
  여러 구간에서 누락·중복·예상 밖 ID를 검사하고 요청 순서로 정렬합니다. 한 구간에
  한 결과만 오면 요청 ID에 대응시킵니다. 일부 형식·문맥 한도 오류는 배치를 나눠 재시도합니다.
  마지막에는 번역 ID 목록과 순서가 전사와 정확히 일치해야 합니다.
- [자막 렌더러](../src/stt_to_subtitle/subtitle.py)는 모든 시작·종료 경계로 시간을 나눕니다.
  같은 화자는 겹치는 동안 나중에 시작한 문장만, 다른 화자는 동시에 표시합니다.
  0.1초 미만의 경계 구간을 건너뛰고 같은 내용의 연속 구간을 합칩니다.
  SRT는 화자별 색상 태그, ASS는 화자 스타일, 웹 미리보기는 WebVTT를 사용합니다.
  표시 행 번호가 달라져도 번역 ID는 유지됩니다.
- [타임라인 편집기](../web/src/components/SubtitleTimelineEditor.tsx)는 원문·번역·화자·시각을
  함께 저장합니다. 새 구간만 새 ID를 받습니다. 번역 문장 수정은
  [프롬프트 개선용 피드백](../README.md#번역-피드백과-프롬프트-개선)으로 기록됩니다.
  사용자가 개선안을 승인해야 이후 작업의 기본 프롬프트가 바뀝니다.

## 진행 확인과 복구

`GET /api/v1/jobs`는 `phase`(단계), `state`(상태), `reason_code`(사유)와
`completed_phase`(이미 끝낸 단계)를 필터로 받습니다. 예를 들어
`?completed_phase=transcription&state=blocked`는 전사를 마친 뒤 현재 차단된 흐름을 찾습니다.
`GET /api/v1/jobs/{job_id}/events`로 해당 단계의 이력을 확인합니다.

| 상황 | 조치와 효과 |
| --- | --- |
| `waiting`이 오래 지속 | [서버 점검과 자원 예약](configuration.md#공유-gpu와-동시성)을 확인합니다. `vram_waiting`이면 Ollama 모델 해제를 기다립니다. |
| 진행 중인 번역을 잠시 멈춤 | `POST …/pause-translation` 후 처리 중인 배치의 저장을 기다립니다. `POST …/resume-translation`으로 이어갑니다. |
| 작업 중단 | `POST …/stop`으로 요청합니다. 진행 중인 전사는 배정된 서버로 취소를 보냅니다. 사용자 중단은 `state=stopped`, `reason_code=user_stop`으로 구분합니다. |
| 저장된 `status`가 `blocked` 또는 `failed` | 원인 해결 후 `POST …/retry`를 사용합니다. 유효한 번역이 있으면 렌더링, 전사가 있으면 번역, WAV만 있으면 전사부터 복구할 수 있습니다. |
| 중단된 작업의 설정 변경 | `POST …/reconfigure-translation`으로 1차·2차에서 프롬프트와 모델을, 외부 검토에서 모델을 변경합니다. 외부 모델은 `provider`와 `model`을 함께 지정합니다. 1차·2차를 번역 서버로 바꾸려면 `use_translation_server=true`를 보냅니다. |
| 완료된 1차·2차 재실행 | `POST …/restart-translation`에 `{}` 또는 선택한 프롬프트·전사 버전을 보냅니다. 외부 모델은 같은 제공자의 `model`을 변경할 수 있습니다. 2차는 원래 사용한 1차 버전을 참조합니다. |
| 완료된 외부 검토 재실행 | `POST …/restart-translation`에 `{}`를 보내면 동일한 두 번역을 다시 비교합니다. [같은 제공자의 모델 변경](../README.md#외부-모델과-중단-작업-재설정)도 가능합니다. |
| 성공한 미디어를 다시 전사 | `POST …/reprocess`에 `{"operation":"transcribe"}`를 보냅니다. |

표의 `…`는 `/api/v1/jobs/{job_id}`입니다. [상태 변환](../src/stt_to_subtitle/job_state.py)에서
내부 `status`와 화면용 `state`를 구분합니다. 예를 들어 1차와 2차 모두 내부 상태
`translation_running`을 쓸 수 있어 단계는 `phase` 또는 `display_phase`로 확인합니다.

Backend는 재기동 시 작업 소유권이 만료된 실행 건을 찾고 원격 작업 ID나 검증된 파일과
저장된 번역 항목을 기준으로 복구합니다. Transcriber 자체가 재기동하면 대기 건은
다시 큐에 넣고 실행 중이던 건은 실패 처리합니다. 두 서비스의 로그와 작업 ID를 구분하세요.

## 코드에서 확인할 위치

| 변경 범위 | 시작점 | 주요 테스트 |
| --- | --- | --- |
| 웹 화면과 API 연결 | [화면](../web/src/app) · [API 호출](../web/src/lib/api.ts) · [상태 표시](../web/src/lib/jobPresentation.ts) | [Backend 라우트](../tests/test_backend_api.py)와 웹 타입 검사 |
| 미디어 탐색과 재생 | [미디어 API](../src/stt_to_subtitle/backend_media_api.py) · [목록 표시](../src/stt_to_subtitle/media_display.py) · [미리보기](../src/stt_to_subtitle/media_preview.py) | [목록](../tests/test_media_display.py) · [미리보기](../tests/test_media_preview.py) |
| 서버 설정과 관측 | [설정 API](../src/stt_to_subtitle/backend_settings_api.py) · [운영 지표](../src/stt_to_subtitle/operational_metrics.py) | [설정](../tests/test_backend_config.py) · [GPU 지표](../tests/test_gpu_monitoring.py) |
| 작업 등록과 복구 | [요청 스키마](../src/stt_to_subtitle/backend_contracts.py) · [작업 API](../src/stt_to_subtitle/backend_jobs_api.py) · [작업 저장소](../src/stt_to_subtitle/job_store.py) | [오케스트레이션](../tests/test_orchestrator.py) |
| 전사와 원격 큐 | [전사 설정](../src/stt_to_subtitle/stt_options.py) · [원격 저장소](../src/stt_to_subtitle/transcription_store.py) | [전사 API](../tests/test_runtime_api.py) · [오탐 검토](../tests/test_transcript_review.py) |
| 번역과 품질 | [서버 배정](../src/stt_to_subtitle/translation_routing.py) · [프롬프트](../src/stt_to_subtitle/translation_prompt.py) | [외부 모델](../tests/test_external_review.py) · [자막](../tests/test_subtitle.py) |
| 독립 CLI | [인자와 실행](../src/stt_to_subtitle/cli.py) · [Kotoba](../src/stt_to_subtitle/kotoba.py) · [파일 출력](../src/stt_to_subtitle/output.py) | [CLI](../tests/test_cli.py) · [출력 형식](../tests/test_output.py) |
| 빌드와 배포 | [이미지별 Python 모듈 선별](../scripts/build_service_package.py) · [CI](../.github/workflows/ci.yaml) | [서비스 경계](../tests/test_service_package.py) · [배포 설정](../tests/test_release_config.py) |
