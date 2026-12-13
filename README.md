# STT to Subtitle

일본어 미디어를 전사하고 단계마다 선택한 모델로 한국어 번역을 만든 뒤 SRT·ASS
자막을 게시하는 로컬 웹 애플리케이션입니다. Web/Backend와 GPU 전사 모델 서버를
분리하므로 한 호스트에서 시작해 독립 GPU 노드로 확장할 수 있습니다.

| 목적 | 안내 |
| --- | --- |
| 처음 설치하고 연결하기 | [처음 실행](#처음-실행) · [기존 데이터 이관](#기존-bind-배포에서-업그레이드) |
| 한 작품을 처리하고 자막 게시하기 | [화면 순서와 API 요청 예시](docs/workflow.md) · [파일 교체 조건](docs/workflow.md#언제-파일이-바뀌는가) |
| 서버·모델·프롬프트 설정하기 | [환경변수와 저장값 우선순위](docs/configuration.md) · [공유 GPU와 동시성](docs/configuration.md#공유-gpu와-동시성) |
| 대기·실패 원인 확인하기 | [상태 점검](docs/configuration.md#상태-점검) · [재시도와 복구](docs/workflow.md#진행-확인과-복구) |
| 코드를 따라가기 | [서비스 구성도](service-split-plan.md) · [처리 단계별 구현과 테스트](docs/workflow.md#코드에서-확인할-위치) |

## 구조

```text
Browser ──▶ Web (Next.js) ──▶ Backend (FastAPI + SQLite)
                                  ├─ FFmpeg 오디오 추출
                                  ├─ 번역·자막 렌더링
                                  ├─ Transcriber 0..N (HTTP/SSE)
                                  ├─ OpenAI 호환 번역 서버 (1차·2차)
                                  └─ 선택적 외부 모델 (1차·2차 번역, 검토, 프롬프트 작성)

Transcriber
  ├─ Hybrid     WhisperX → 선택적 stable-ts 재분할 → OWSM 점검 → 필요 시 Kotoba → 결합
  └─ WhisperJAV Anime Whisper·Qwen 결합 → 강제 정렬 → 화자 배정
```

`compose.yaml`은 Web과 Backend만 실행합니다. 전사 모델 서버는
`compose.transcribers.yaml`의 `hybrid` 또는 `whisperjav` 프로필로 독립 실행하며
Backend와 Docker 프로젝트·호스트·클라우드 사업자를 공유할 필요가 없습니다.
Backend는 전사 모델 서버가 하나도 없어도 정상 기동합니다.

Backend는 전사 모델 서버와 번역 서버를 직접 등록·관리합니다. 같은 GPU를 쓰는
endpoint에는 동일한 `resource_group_id`를 지정하십시오. 기본 그룹
`local-gpu`의 기본 capacity는 1입니다. 번역 서버의 `동시 작업`은 동시에 처리할
작품 수, `작업당 워커`는 한 작품에서 병렬 처리할 번역 청크 수입니다. 예를 들어
`1 × 3`은 한 작품에 워커 3개를 배정합니다. 기존 번역 서버의 capacity 값은
업그레이드 시 `1 × 기존 값`으로 이전됩니다. 서버를 추가·비활성화하거나
용량을 변경하면 대기 작업 배정과 요청 한도가 자동으로 조정됩니다.
같은 그룹에서 전사와 번역을 동시에 실행하지 않습니다.

## 전사 방식

신규 작업에서 선택할 수 있는 전사 방식은 두 가지입니다.

- `hybrid`는 WhisperX 원문을 항상 보존합니다. 기본적으로 구조적 이상이 있거나
  OWSM이 누락을 의심한 구간만 Kotoba로 다시 전사하고, 검증된 결과를 원문 옆에 추가합니다.
  의미 기반 자동 중복 제거는 하지 않습니다. 누락 억제를 우선하므로 사용자가
  과다 전사를 삭제하는 검수 흐름에 맞습니다.
- `whisperjav`는 저장소에 포함된 [WhisperJAV 코드](src/stt_to_subtitle/vendor/whisperjav/VENDOR.md)와
  고정된 모델 구성을 사용합니다. Hybrid의 OWSM/Kotoba 설정은 이 경로로 전달되지 않습니다.

Hybrid 안의 WhisperX, OWSM, Kotoba 작업은 순차 subprocess로 실행됩니다. 한
작업에서 여러 ASR 모델이 동시에 GPU를 사용하지 않습니다. WhisperX word 결과가
있으면 stable-ts regroup를 적용하고, 알려진 모델 timestamp 결함은 번역 전
정규화 경계에서 보정합니다.

전사 비교 생성 UI/API는 제공하지 않습니다. 이전 비교 작업과 산출물은 삭제하지
않고 일반 테스트 작업 이력으로 계속 조회할 수 있습니다.

## 저장소 경계

메인 Compose에서 Backend가 사용하는 호스트 경로는 두 개입니다.

| 변수 | 컨테이너 경로 | 내용 |
| --- | --- | --- |
| `MEDIA_PATH` | `/media` | 원본 미디어와 게시된 SRT·ASS |
| `TRANSCRIPTION_AUDIO_PATH` | `/var/lib/stt-audio` | 재사용 가능한 16 kHz 전사용 WAV |

작업 DB, 전사·번역 JSON, 내부 SRT·ASS, revision과 generation은 Compose named
volume `backend-data`에 저장됩니다. 각 Transcriber의 상태 DB와 결과는 프로필별
named volume에, 업로드한 WAV와 모델 캐시는 각각 별도 호스트 경로에 저장됩니다.
모델 가중치는 최초 사용 시 해당 Transcriber가 다운로드합니다.
[저장 위치와 백업](docs/configuration.md#저장-위치와-백업)에서 경로별 보존 범위를 확인하세요.

`docker compose down -v`는 영속 volume을 삭제하므로 사용하지 마십시오.

## 처음 실행

기본 배포는 Docker Engine/Compose와 Linux amd64를 사용합니다. 전사 서버에는
NVIDIA GPU와 Container Toolkit, Pyannote 사용 조건을 승인한 Hugging Face 읽기 토큰이
필요합니다. 1차와 2차에서 각각 OpenAI 호환 번역 서버 또는 외부 모델을 선택할 수 있습니다.

아래 복사 명령은 신규 설치용입니다. 기존 bind 배포는 먼저 [데이터 이관 절차](#기존-bind-배포에서-업그레이드)를 확인하세요.
저장소 루트에서 Docker를 사용할 수 있는 일반 계정으로 실행합니다.

```bash
cp .env.compose.example .env.compose
chmod 600 .env.compose
mkdir -p ./media ./audio
```

`.env.compose`에서 `MEDIA_PATH`, `TRANSCRIPTION_AUDIO_PATH`, `TRAEFIK_HOST`를
설정합니다. 실제 폴더는 미리 만들고 Backend 계정(`1000:1000`)의 쓰기 권한을
확인하세요. 기본 배포는 기존 Traefik 네트워크와 `lan-only@file` 미들웨어를
사용하고 Web 포트를 호스트에 직접 게시하지 않습니다. 다른 프록시를 사용하면
Web의 네트워크와 게시 설정을 조정합니다. `STT_BASE_URL`은 비워 두고 나중에
설정 화면에서 전사 서버를 추가할 수 있습니다.

```bash
./scripts/compose.sh --env-file .env.compose config --quiet
./scripts/compose.sh --env-file .env.compose build web backend
./scripts/compose.sh --env-file .env.compose up -d web backend
```

GPU 호스트에서 전사 모델 서버를 준비합니다.

```bash
cp .env.transcribers.example .env.transcribers
chmod 600 .env.transcribers
```

`.env.transcribers`의 `HF_TOKEN` 예시 값을 교체하고 `STT_API_TOKEN`과 게시 주소를
설정합니다. [프로필별 volumes](compose.transcribers.yaml)에서 작업·모델 폴더의
호스트 경로와 전사 계정의 쓰기 권한을 확인한 다음 실행합니다.

```bash
./scripts/compose.sh -f compose.transcribers.yaml \
  --env-file .env.transcribers --profile hybrid config --quiet
./scripts/compose.sh -f compose.transcribers.yaml \
  --env-file .env.transcribers --profile hybrid build hybrid
./scripts/compose.sh -f compose.transcribers.yaml \
  --env-file .env.transcribers --profile hybrid up -d hybrid
```

WhisperJAV는 위 명령에서 프로필명과 서비스명을 모두 `whisperjav`로 바꿉니다. 두 전사
서비스는 서로 독립적으로 기동됩니다. 한 GPU에서 둘을 동시에 처리하지
않으려면 하나만 실행하거나 Backend에서 같은 resource group에 capacity 1로
등록하십시오.

`https://<TRAEFIK_HOST>`에서 **설정 → 전사 모델 서버**를 열고 Backend에서 접근할 수 있는
주소와 토큰을 등록합니다. 기본 게시 포트는 Hybrid 8100, WhisperJAV 8101입니다.
번역 서버를 사용하는 단계는 해당 그룹에서 주소와 사용할 모델을 지정하고 활성화합니다.
Venice AI나 OpenRouter를 쓸 단계는 [외부 모델 설정](docs/configuration.md#외부-모델-api-키)을 확인합니다.
이제 [한 작품 처리하기](docs/workflow.md#한-작품-처리하기)를 따라 진행하세요.

### Ollama를 같은 GPU에서 사용할 때

Backend가 Hybrid·WhisperJAV 전사의 Ollama VRAM 조정을 담당합니다.
보호 기능을 켜면 작업을 `vram_waiting`에 두고 `.env.compose`의
`OLLAMA_VRAM_GUARD_TARGET_MODEL`과 정확히 일치하는 모델만 Ollama native API로
언로드합니다. 대상 모델이 VRAM에서 내려간 뒤에만 Runtime에 전사를
요청하며, 전사 종료 때까지 재등장을 감시합니다. 전사 중 모델이 다시 올라오면
원격 전사 취소를 요청합니다. 해제 대기 시간이 초과되거나 모델이 재등장하면 작업을
`blocked` 상태와 `vram_busy` 사유로 기록합니다. 이 작업은 수동 재시도할 수 있습니다.
기본값은 비활성화이며, 공유 GPU에서 guard가 필요할 때만 다음 두 값을 함께
지정합니다.

대시보드의 GPU VRAM 사용량을 누르면 현재 로드된 Ollama 모델을 확인하고
개별 모델을 언로드할 수 있습니다. 이 기능도 같은 Ollama URL 설정을 사용합니다.

```dotenv
OLLAMA_VRAM_GUARD_BASE_URL=http://host.docker.internal:11434
OLLAMA_VRAM_GUARD_TARGET_MODEL=example-model:latest
```

예시 모델명을 실제 태그까지 포함한 이름으로 교체합니다. 공유하는 번역 서버의
신규 요청을 막고 실행 중인 요청이 끝날 때까지 기다리려면 해당 호스트를
`TRANSLATION_STT_HARD_BREAKER_HOSTS`에 지정합니다. Backend 밖의 요청은 미리 차단할 수 없습니다.
**VRAM 보호 설정 없이 호스트 목록만 지정하면** 기본 전사 서버 작업 전에 일치하는
Ollama에서 로드한 모든 모델의 해제를 시도합니다.
[두 방식의 적용 범위](docs/configuration.md#ollama와-메모리를-함께-쓸-때)를 확인하세요.

## 기존 bind 배포에서 업그레이드

6.0.0은 Backend 영속 데이터를 named volume으로 옮깁니다. 기존 DB나 산출물을
직접 이동하거나 삭제하지 마십시오. 먼저 새 `TRANSCRIPTION_AUDIO_PATH`를 정합니다.
기존 작업 경로를 그대로 지정하면 대용량 WAV를 복사하지 않고 재사용할 수 있습니다.

```dotenv
TRANSCRIPTION_AUDIO_PATH=/path/to/legacy-work
```

작업을 중지하고 Backend를 내린 다음 읽기 전용 원본에서 일회성 이관을 실행합니다.
이관 도구는 SQLite online backup과 `quick_check`, 일반 파일 SHA-256 검증을
수행합니다. 일반 파일 내용이 다르면 중단하고, 이미 존재하는 정상 SQLite DB는
그대로 사용합니다. 따라서 새 Backend가 빈 DB를 생성하기 전에 이관해야 합니다.
먼저 `.env.compose`에 기존 `BACKEND_STATE_PATH`, `BACKEND_WORK_PATH`,
`TRANSLATION_STATE_PATH`와 새 `TRANSCRIPTION_AUDIO_PATH`를 지정하고 실제 폴더를 확인하세요.

```bash
./scripts/compose.sh --env-file .env.compose stop backend
./scripts/compose.sh -f compose.yaml -f compose.migrate.yaml \
  --env-file .env.compose --profile migrate run --rm storage-migrate
./scripts/compose.sh --env-file .env.compose up -d backend web
```

정상 기동 후에도 legacy 원본은 사용자가 별도로 백업을 확인하고 정리할 때까지
그대로 남겨 두십시오.

## 번역 피드백과 프롬프트 개선

작업 상세에서 번역 문장을 수정하면 새 immutable manual generation이 생성되고,
원문·모델 번역·사용자 수정·인접 문맥이 피드백으로 기록됩니다.

- 1차 번역 결과의 수정은 translation prompt 자료가 됩니다.
- 2차·외부 검토·최종 결과의 수정은 review prompt 자료가 됩니다.
- 각 피드백은 설정 화면에서 개선 표본 포함 여부를 바꿀 수 있습니다.
- 개선안은 사용자가 명시적으로 요청할 때만 생성됩니다.

한 카테고리와 단계에서 현재 prompt revision에 속한 최소 20개 cue와 3개 작업이
필요합니다. 최신 유효 피드백 최대 200개를 작업 단위로 80/20 train/holdout에
나눕니다. 현재 prompt와 후보 prompt의 holdout 점수·회귀 목록을 확인한 뒤
**승인하고 활성화**해야 새 immutable revision이 적용됩니다. 기준 revision이 이미
바뀐 후보는 승인할 수 없습니다. endpoint credential은 피드백, 제안 기록이나
결과 메타데이터에 저장하지 않습니다.

## 외부 모델과 중단 작업 재설정

**1차와 2차에서 사용할 모델을 각각 선택합니다.** 기본값은 각 단계의 번역 서버 자동 배정입니다.
이 경우 Venice AI와 OpenRouter 키가 없어도 됩니다. 외부 모델을 선택하면 해당 단계에만
적용하며 별도의 번역 서버가 필요 없습니다. 1차에 Venice AI를 사용하고 2차에 번역 서버를
사용하거나, 1차와 2차에 서로 다른 외부 모델을 선택할 수 있습니다.

| 작업 | 입력 | 실행할 모델 | 자막 게시 |
| --- | --- | --- | --- |
| 1차 번역 | 완료된 전사본 | `draft` 그룹 또는 선택한 외부 모델 | 완료 시 영상 옆에 SRT·ASS 자동 게시 |
| 2차 번역 | 1차 번역과 원문 | `review` 그룹 또는 선택한 외부 모델 | 1차 자막 백업 후 자동 교체 |
| 외부 검토 | 2차와 해당 1차 번역, 원문 | 별도로 선택한 외부 모델 | 교체 선택 시 게시 |

1차가 완료되면 영상과 같은 폴더에 `파일명.ko.srt`와 `파일명.ko.ass`가 생성됩니다.
2차가 준비되면 해당 1차 자막을 `파일명.ko.draft.srt`와 `파일명.ko.draft.ass`에
백업하고 두 기본 파일을 교체합니다. 번역 JSON과 자막 버전 이력도 유지합니다.

**외부 검토**는 완료된 2차 작업에서 직접 요청합니다. 1차·2차에 외부 모델을 써도
검토가 자동 실행되지 않습니다. 전사 오탐 검토와 프롬프트 작성도 별도 기능입니다.

외부 모델은 **설정 → 외부 모델**에서 OpenRouter 또는 Venice AI의 API 키를 입력한 뒤
**저장 및 연결 점검 → 사용 모델** 순서로 등록합니다. [Venice AI 키 발급](https://venice.ai/settings/api)에서
Inference 키를 만들 수 있습니다.
OpenRouter의 **요청 설정**에서 선택 모델의 기본 제공 업체와 **ZDR 요청 적용**을 저장합니다.
1차와 2차 번역은 작업마다 제공 업체를 바꿀 수 있습니다. 서로 다른 영상의 1차와 2차, 외부 검토는
각각 한 건씩 동시에 실행할 수 있습니다. API 설정 절차는 [외부 모델 설정](docs/configuration.md#외부-모델-api-키)에 정리했습니다.

Backend DB 이전 시 OpenRouter 설정과 작업 이력은 유지하고 지원이 종료된 제공자의
DB 인증 정보는 제거합니다. 중단된 작업은 작업 상세의 **중단 작업 설정 변경**에서
1차·2차의 프롬프트나 모델을 변경하고 외부 모델과 번역 서버 사이를 전환할 수 있습니다.
일반 재시도는 기존 모델 설정을 유지합니다. 외부 검토는 전용 지침과 비교 대상을 유지하며
외부 모델을 변경할 수 있습니다.
번역 서버를 추가하면 대기 중인 작업을 새로 배정하며 이미 시작한 요청은 옮기지
않습니다. 중단 작업에서 서버 모델만 바꾼 경우 **현재 모델로 다시 번역**을 누르면
기존 완료 번역 파일을 재사용하지 않고 새 번역 버전을 만듭니다.

새 작업에서 외부 모델로 번역하거나 검토할 때는 배치당 최대 120개 세그먼트 또는 원문 24,000자 중
먼저 도달하는 한도를 적용하고 최대 16,384토큰을 요청합니다. 번역 서버의 기본값은
30개·6,000자·4,096토큰입니다. 외부 배치 한도는 작업별로 저장합니다. 응답 형식이나
문맥 한도 오류가 발생하면 배치를 나눠 더 작은 요청을 보냅니다.

OpenRouter로 완료한 1차·2차 번역이나 외부 검토의 `POST /api/v1/jobs/{job_id}/restart-translation` 요청에
`{"upstream_provider":"wafer"}`처럼 제공자 slug를 지정하면 새 번역 generation을
만들어 처음부터 다시 처리합니다. 지정한 제공자는 작업에 저장되고
`provider.only`·`allow_fallbacks=false`로 고정되며, 제공자 장애 시 다른 곳으로
전환하지 않습니다. 각 배치의 실제 제공자·가이드라인 해시·캐시 토큰 수는 작업
이벤트에 기록됩니다.
외부 모델로 실행한 작업은 요청에 `model`을 함께 지정해 같은 공급자의 다른 등록
모델로 재번역할 수 있습니다. 생략하면 기존 모델과 제공자 고정을 유지합니다.
다른 모델로 변경하면 새 모델의 기본 제공 업체를 사용합니다. `upstream_provider`를 함께 지정해 변경할 수 있습니다.
Venice AI에는 이 필드를 생략합니다.

OpenRouter에는 각 배치마다 해당 단계의 지침을 `system` 메시지로 보내고,
번역할 구간과 참조 문맥은 `user` 메시지의 JSON으로 보냅니다. 별도 초기 안내
호출이나 모델 간 대화 기록 공유는 하지 않습니다. JSON Schema와
`provider.require_parameters=true`로 요청하며, 응답의 구간 ID·누락·중복을 다시 검사합니다.
확인 대상인 DeepSeek V4, Qwen 3.8, GLM 5.3, Kimi K3에는 OpenRouter의
정규화된 `reasoning.effort=low`를 사용하고 reasoning 텍스트를 결과에서 제외합니다.
추론을 강제로 끄는 `reasoning_effort=none`은 OpenRouter로 보내지 않습니다.
요청 형식과 라우팅 기준은 [OpenRouter API](https://openrouter.ai/docs/api_reference/overview),
[파라미터 지원 라우팅](https://openrouter.ai/docs/guides/routing/provider-selection#requiring-providers-to-support-all-parameters),
[Reasoning 설정](https://openrouter.ai/docs/guides/best-practices/reasoning-tokens)을 따릅니다.

## 선택적 전사 오탐 검토

**설정 → 전사 후 자동 LLM 검토**에서 사용 여부, 외부 제공자, 모델과 OpenRouter
추론 제공 업체를 목록에서 선택해 저장합니다. 초기값은 비활성이며 코드에 특정 모델을 고정하지
않습니다. 활성화 후 등록하는 전사 작업은 선택한 설정을 저장하고,
전사 완료 후 오탐 검토를 실행하고 병합·화자 수정을 자동 반영합니다.
1차 번역은 검토 진행 중이나 실패 후에도 시작할 수 있습니다. 이후 전사가 수정되면
기존 1차 입력은 유지되고 새 1차 작업에서 수정본을 사용합니다. 완료된 이전 전사는 상세의 **전사 오탐 검토**에서
직접 검토할 수 있습니다. 길이가 0인 구간, 짧은 단어 조각, 짧은 구간에서
왕복하는 화자 표기를 주변 문맥과 함께 검토합니다. 배치당 대상은 최대 120개 구간,
원문 24,000자이며, 완료된 배치는 저장해서 Backend 재시작 후 남은 배치부터 이어갑니다.
배치로 보낸 모든 구간은 입력 필드 구분 없이 수정·병합할 수 있습니다.
OpenRouter는 선택 모델에 맞는 추론 제공자 slug를 지정해야 하며 모든 배치에 같은
검토 지침과 `provider.only`·`allow_fallbacks=false`를 적용합니다.
각 배치의 모든 시도는 검토 디렉터리의 `debug/batch-<번호>-attempt-<시도>-<고유값>.json`에
요청·응답과 검증 결과를 저장합니다. HTTP 제공자는 실제 전송 본문과 파싱 전 응답 원문도
보존하며, 실패한 수정안의 번호·ID 검사 내역과 traceback을 남깁니다. 인증 헤더와 API 키는
기록하지 않습니다. 재시도와 재시작은 기존 진단 파일을 덮어쓰지 않습니다.

자동 반영을 켜면 화자 수정과 함께 **시간이 겹치지 않고 전체 길이가 양수인 연속 구간**의
병합을 반영합니다. 화자 표기가 다르거나 길이가 0인 조각도 합칠 수 있습니다.
병합 텍스트는 LLM이 보낸 값을 사용하며, 비어 있으면
대상 원문을 순서대로 이어 붙입니다. 첫 구간 ID와 전체 시작·종료 범위를 한 줄에 남기며
뒤쪽 구간과 시간 행을 제거합니다.
실제 겹친 음성은 자동 병합하지 않습니다. 원문 치환과 시간 이상은 확인 대상으로 남깁니다.
시간 확인 제안은 세그먼트별로 표시합니다. 모델이 여러 구간을 한 시간 확인 제안에
묶어도 코드에서 각각 분리하며, 각 구간의 원래 시작·종료 시간을 유지합니다.
외부 모델이 제안한 시간을 자동 생성하거나 새 전사의 화자 ID를 기존 화자와 동일시하지
않습니다. 기존 전사 파일과 이미 생성된 번역 작업의 입력 snapshot은 보존됩니다.
수정된 전사 revision에서 새 1차 번역 작업을 생성할 수 있습니다.

**이 구간 우선 재탐지**는 앞뒤 1.5초를 포함한 최대 60초 음성을 별도 전사 작업으로
만듭니다. 오디오 추출과 호환 전사 서버 배정 모두 일반 대기 작업보다 우선하며,
이미 실행 중인 작업은 중단하지 않습니다. 재탐지 오디오를 추출하는 동안에는 다음
호환 전사 슬롯을 확보합니다. 재탐지 결과는 같은 외부 모델이 추가 근거로 검토합니다.
이 보조 작업은 전체 영상의 최신 전사나 재사용할 오디오로 선택하지 않습니다.
동일 STT의 재전사는 같은 오류를 반복할 수 있으므로 자동 실행하지 않습니다.

자동 검토 설정은 `PUT /api/v1/settings/transcript-review`의
`enabled`, `provider`, `model`, `upstream_provider`로 저장하며 `/api/v1/settings`의
`transcript_review`에서 조회합니다. 설정 저장은 모델 추론을 호출하지 않습니다.

API는 `POST /api/v1/jobs/{job_id}/transcript-reviews`에
`provider`, `model`, OpenRouter의 `upstream_provider`, 선택적인 `auto_apply_safe`를 받습니다.
`auto_apply_safe`의 API 기본값은 `false`이며, 화면에서 직접 검토할 때는 기본 체크되어 있습니다.
조회는 같은 경로의 `/latest`,
실패한 배치 재시도는 `/{review_id}/resume`, 구간 재탐지는
`/{review_id}/audio`(`proposal_id`), 반영은 `/{review_id}/apply`
(`proposal_ids`, `audio_confirmed`)를 사용합니다. 조회만으로 외부 요청을 시작하지 않습니다.

[미디어의 작업 단계와 자막 상태](docs/workflow.md#미디어에서-작업과-게시-상태-확인하기)로
전사만 끝낸 파일, 미게시 번역, 게시 후 SRT·ASS가 누락된 파일을 찾을 수 있습니다.
카드의 단계나 누락 표시를 누르면 해당 작업 상세가 열립니다.

작업 목록의 **완료한 단계 → 전사 완료**를 누르면 후속 번역의 진행 여부와 관계없이
전사를 끝낸 작업을 찾습니다. **현재 단계**와 **현재 상태**는 현재 실행 상황을
추가로 좁힐 때 사용합니다. 완료한 단계를 새로 선택하면 이전 단계·상태 조건은
해제됩니다. 이 필터는 작업 기록을 조회하며 큐나 실행 설정을 변경하지 않습니다.

## 처리 흐름

전사 후 LLM 오탐 검토·수정은 설정에 따라 자동 실행합니다. 1차·2차 번역은
각각 독립 작업으로 요청합니다. [작업 흐름과 API 예시](docs/workflow.md)에서
각 단계에 전달할 ID와 중단 작업 재개 방법을 확인할 수 있습니다.

```text
미디어 → 오디오 추출 → 전사
완료 전사 → 선택적 전사 오탐 검토·수정 → 수정된 전사 버전
완료 전사 또는 수정된 전사 버전 → 1차 번역 → 한국어 SRT·ASS 자동 게시
1차 결과 → 2차 번역 → 1차 자막 백업 → 한국어 SRT·ASS 교체
해당 1차·2차 결과 → 선택적 외부 검토
외부 검토 결과 → 시작할 때 선택한 경우에만 SRT·ASS 교체
```

외부 검토를 시작할 때 자막 교체 여부를 묻습니다. **아니오, 유지**를 선택해도
외부 검토 작업은 실행되며 미디어의 자막은 2차 번역본으로 남습니다. **예, 교체**를
선택하면 외부 검토가 완료된 뒤 그 결과를 게시합니다.

전사 revision, 번역 generation, 자막 generation은 불변 이력으로 보존됩니다.
실제 다른 화자의 동시 발화는 유지하고 같은 화자의 겹친 행은 새 발화로
교체합니다. 렌더링 과정에서 번역 segment ID를 변경하지 않습니다.

작업 상세의 최종 번역 차수에서는 **타임라인 편집**을 열어 영상 미리보기, 선택
세그먼트 속성, 자막 타임라인을 한 작업공간에서 편집할 수 있습니다. **이 위치에 새
세그먼트 추가**는 현재 영상 재생 위치에 2초 길이 클립을 만들고, 새 클립을 선택한 뒤
화면 가운데로 이동시킵니다. 이후 원문과 한국어 자막을 입력하고 시간을 조정합니다.
클립은 이동·트림하거나 삭제할 수 있으며 원문, 번역, 화자와 시작·종료 시각을 함께
저장합니다. 기존 segment ID는 유지하고 새 세그먼트에만 새 ID를 부여합니다.

대형 작업의 상세 화면은 편집에 필요한 경량 전사·번역 데이터만 읽고 화면에 보이는
자막 행과 타임라인 클립만 렌더링합니다. 완료 작업은 자동 폴링을 중단하며, 사용자가
직접 누르는 새로고침은 계속 지원합니다. 저장할 때 전사 revision, 번역 generation,
자막 generation을 불변 이력으로 만들고, 미디어의 SRT·ASS는 **자막 파일 생성**을
다시 승인할 때까지 교체하지 않습니다.

## Transcriber HTTP 계약

- `GET /healthz`, `GET /readyz`
- `POST /v1/transcriptions`에 `Idempotency-Key` 헤더와 multipart `audio`(모노 16 kHz PCM16 WAV), `options`(JSON 문자열) 제출
- `GET /v1/transcriptions/{job_id}`로 상태 조회
- `GET /v1/transcriptions/{job_id}/events`로 진행 상황 구독(SSE)
- `GET /v1/transcriptions/{job_id}/result`로 결과 조회
- `POST /v1/transcriptions/{job_id}/cancel`로 취소 요청

`STT_API_TOKEN`을 설정했다면 `/v1/transcriptions`와 하위 경로에 Bearer 인증이 필요합니다.
요청한 장치를 사용할 수 없거나 활성화한 모든 전사 방식의 준비 검사가 실패하면
`/readyz`가 503을 반환합니다. CPU로 자동 전환하지 않습니다.

## GPU 관측

[GPU 관측 프로젝트](gpu-observability/README.md)는 DCGM Exporter, Prometheus,
Grafana를 제공합니다. 이 구성의 Prometheus는 메인 앱 네트워크에 참여해 Backend 지표를
수집합니다. Backend가 GPU 지표를 읽으려면 `GPU_PROMETHEUS_URL`을 지정합니다.
관측 서비스가 없어도 전사·번역은 계속 동작합니다.

## 호스트 Transcriber

호스트 API 명령은 `stt-transcriber`이며 `stt-runtime`과 `stt-api`는 호환 별칭입니다.
현재 API의 Hybrid와 WhisperJAV는 별도 모델 환경을 요구하고 MPS를 지원하지 않습니다.
`.env.stt.example`의 MPS 설정만으로는 두 방식 모두 준비되지 않습니다.
[호스트 전사 환경 구성](scripts/stt-runtime/README.md)과
[단일 파일 CPU 전사 CLI](docs/configuration.md#호스트-실행과-cli)를 구분해 사용하세요.

## 보안

- `HF_TOKEN`과 API token은 runtime 환경으로만 전달합니다.
- credential을 이미지 build argument, Git, 로그, 산출물 메타데이터에 넣지 않습니다.
- 애플리케이션 자체 사용자 인증은 없으므로 신뢰할 수 있는 네트워크와 HTTPS reverse
  proxy 안에서 운영하십시오.
- Transcriber 포트는 Backend가 접근할 주소에만 노출하십시오.

## 개발 검증

Python 3.11 가상환경에서 `python -m pip install -r requirements-test.txt`로
테스트 의존성을 설치합니다. 모델 다운로드 없이 아래 검증을 선택해 실행할 수 있습니다.
문서·배포 설정만 바꾼 경우에는 관련 Compose 구성과 문서 예시를 확인합니다.

```bash
make test
make check
./scripts/compose.sh --env-file .env.compose.example config --quiet
./scripts/compose.sh -f compose.transcribers.yaml \
  --env-file .env.transcribers.example --profile hybrid config --quiet
./scripts/compose.sh -f compose.transcribers.yaml \
  --env-file .env.transcribers.example --profile whisperjav config --quiet
```

웹 코드를 수정했다면 `web/`에서 `npm ci`로 의존성을 설치하고 `npm run typecheck`,
`npm run lint`, `npm run build`로 검증할 수 있습니다. 로컬 개발 서버는
`BACKEND_ORIGIN=http://127.0.0.1:8080 npm run dev`처럼 Web 프로세스에서 접근할 수 있는
Backend 주소를 지정해 시작합니다.

실제 품질 테스트에는 합법적으로 사용할 수 있는 짧은 fixture만 사용하고 미디어,
민감한 전사문과 모델 cache는 커밋하지 마십시오.
