# 설정과 운영

[처음 실행](../README.md#처음-실행) · [단계별 작업과 API](workflow.md) · [GPU 관측](../gpu-observability/README.md)

**최소 구성**은 읽고 쓸 수 있는 미디어·WAV 폴더와 Web·Backend입니다.
전사를 시작하려면 선택한 방식을 지원하는 Transcriber가 필요하고, 한국어 자막까지
만들려면 1차와 2차 각각에 번역 서버 또는 외부 모델을 준비합니다. 기본 Compose는 번역 모델을 띄우지 않습니다.

[설정 우선순위](#초기값과-저장값의-우선순위) · [Web과 Backend](#web과-backend) ·
[전사 옵션](#작업별-전사-옵션) · [번역 모델](#번역과-외부-모델) · [공유 GPU](#공유-gpu와-동시성) ·
[백업](#저장-위치와-백업) · [상태 점검](#상태-점검) · [CLI](#호스트-실행과-cli)

## 설정을 어디서 바꾸는가

| 바꿀 항목 | 위치 | 적용 시점 |
| --- | --- | --- |
| 미디어 경로, 프록시, 추출 수, 번역 제한, GPU 관측 | [메인 환경 예제](../.env.compose.example) → `.env.compose` | Web·Backend 구성 재적용 |
| 전사 포트, 장치, 모델 캐시, 기본 배치 | [전사 환경 예제](../.env.transcribers.example) → `.env.transcribers` 및 [전사 Compose](../compose.transcribers.yaml) | 해당 프로필 재적용 |
| 전사 서버 등록, 번역 그룹, 용량과 모델 | **설정** 또는 `/api/v1/transcribers`, `/api/v1/translation-groups/{stage}/servers` | 저장 후 배정에 반영. 실행 중인 요청은 유지 |
| 외부 모델 인증, 전사 후 자동 검토, 프롬프트 | **설정** 또는 `/api/v1/settings` 하위 경로 | 자동 검토는 전사 등록 시, 프롬프트와 모델 선택은 각 번역·검토 작업 생성 시 저장 |
| 추출 구간, 트랙, 전사 방식과 세부 옵션 | `POST /api/v1/jobs`의 `options` | 해당 작업에 저장. 미디어 화면은 `backend`만 전송 |
| Docker를 쓰지 않는 전사 API | [호스트 환경 예제](../.env.stt.example)와 실행 프로세스의 환경 | 프로세스 재시작 |

`--env-file`은 Compose 파일의 변수 치환에 쓰입니다. 같은 이름의 셸 환경변수가
있으면 그 값이 우선합니다. 컨테이너에는 Compose가 전달하거나 이미지가 정의한
환경변수가 적용됩니다. 예를 들어 `.env.transcribers`에 `STT_MAX_UPLOAD_BYTES`만
추가해도 현재 Compose는 그 값을 전달하지 않습니다. 이런 항목은 해당 서비스의
`environment`에 명시해야 합니다.

```bash
# 저장소 루트에서 실제 환경 파일의 문법과 서비스 이름만 확인
./scripts/compose.sh --env-file .env.compose config --quiet
./scripts/compose.sh --env-file .env.compose config --services
./scripts/compose.sh -f compose.transcribers.yaml \
  --env-file .env.transcribers --profile hybrid config --quiet

# 환경 변경 후 필요한 프로젝트에 적용
./scripts/compose.sh --env-file .env.compose up -d web backend
./scripts/compose.sh -f compose.transcribers.yaml \
  --env-file .env.transcribers --profile hybrid up -d hybrid
```

WhisperJAV를 사용하려면 위 명령의 프로필명과 서비스명을 모두 `whisperjav`로 바꿉니다.
코드, Dockerfile, 빌드 인자가 바뀌면 이미지를 다시 빌드합니다. 실행 중인 작업이 있다면 먼저 완료 또는
중단 상태를 확인하세요. 실제 토큰이 든 환경으로 `config` 전체를 출력하면 치환된 값이
노출될 수 있습니다. 예제 파일과 비밀값이 들어간 로컬 복사본을 구분하세요.

### 초기값과 저장값의 우선순위

1. **기본 전사 서버**는 [Backend 초기화](../src/stt_to_subtitle/orchestrator.py) 시 DB에
   저장된 기본 서버가 있으면 그 값을, 없으면 `STT_BASE_URL`과 `STT_API_TOKEN`을 읽습니다.
   예외적으로 구형 내부 서비스 주소를 새 환경 주소로 이관합니다. 기본 서버의 주소와
   토큰은 `PUT /api/v1/settings/servers`로 저장할 수 있습니다. 전사 서버 목록에서
   기본 서버는 GPU 공유 그룹과 배치 크기만 수정할 수 있습니다.
2. **기본 번역 서버**는 [각 그룹의 저장소](../src/stt_to_subtitle/translation_store.py)에
   `builtin` 행이 없을 때 `TRANSLATION_BUILTIN_*`로 초기화합니다. 주소가 빈 상태로
   처음 실행해도 행이 생깁니다. 기존 행의 주소·토큰·활성화·용량은 설정 화면에서
   변경하세요. 환경 파일을 수정하고 재기동해도 저장된 값은 유지됩니다.
3. **Hybrid 배치 크기**는 배정된 전사 서버의 `whisperx_batch_size` → 작업의
   `options.batch_size` → 전사 프로세스의 `WHISPERX_BATCH_SIZE` 순입니다.
   Kotoba는 서버의 `kotoba_batch_size` → `STT_BATCH_SIZE` 순입니다. 서버별 값을
   지우면 기본값을 다시 사용합니다. 서버별 재정의 범위는 1~64입니다.
4. **1차·2차 번역**은 생성 시 프롬프트 내용과 버전을 기록합니다. 기본값은 해당 단계에서
   활성화한 번역 서버 자동 배정입니다. 외부 모델을 명시하면 제공자와 모델 및 배치 제한을
   해당 작업에만 저장합니다. 다음 단계에서는 모델을 새로 선택합니다.
5. **외부 검토**는 요청 시 비교할 두 번역 버전, 제공자와 모델, 외부 배치 제한을 기록합니다.
   외부 인증 정보는 별도 저장하므로 재시도 시에도 유효해야 합니다.

## Web과 Backend

[compose.yaml](../compose.yaml) 기준입니다. 기본 구성은 두 서비스의 8080 포트를
Docker 네트워크 안에서만 노출합니다. 브라우저 접속 주소는 `https://<TRAEFIK_HOST>`입니다.

| 변수 | 기본값과 역할 |
| --- | --- |
| `WORKSPACE` | `.`. 두 프로젝트의 이미지 빌드 컨텍스트 |
| `MEDIA_PATH` | `./media` → `/media`. 원본 읽기, 게시 폴더에 자막 쓰기 |
| `TRANSCRIPTION_AUDIO_PATH` | `/var/lib/stt-audio`에 마운트. 미지정 시 `BACKEND_WORK_PATH`, 그다음 `./audio` |
| `TRAEFIK_HOST` | 필수. 스킴과 경로를 뺀 호스트명 |
| `TRAEFIK_NETWORK`, `TRAEFIK_ENTRYPOINT`, `TRAEFIK_CERT_RESOLVER` | `proxy`, `websecure`, `letsencrypt`. 외부 네트워크와 `lan-only@file` 미들웨어가 준비돼 있어야 함 |
| `APP_NETWORK_SUBNET`, `BACKEND_APP_IPV4`, `WEB_APP_IPV4` | `172.24.0.0/16`, `172.24.0.2`, `172.24.0.3`. 다른 네트워크와 겹치면 함께 조정 |
| `WEB_PUID`, `WEB_PGID` | Web 실행 계정. 각각 `1000` |
| `BACKEND_ORIGIN` | Web이 요청을 전달할 대상. 기본 `http://backend:8080`. `/api/v1`은 요청에서 붙음 |
| `BACKEND_FORWARDED_ALLOW_IPS` | Compose 기본 `*`. 전달 헤더를 신뢰하는 범위이므로 신뢰할 프록시로 접근을 제한 |
| `BACKEND_AUDIO_WORKERS` | 동시 FFmpeg 추출 수, 1 이상. 미지정 시 구형 `WEB_AUDIO_WORKERS` 또는 `1` |
| `STT_BASE_URL`, `STT_API_TOKEN` | 기본 전사 서버 주소와 선택적 Bearer 토큰. 기본 빈 값 |

두 호스트 폴더는 시작 전에 만들어야 합니다. [Backend 이미지](../Dockerfile.backend)는
`app`(UID/GID `1000:1000`)으로 실행합니다. 예제의 `BACKEND_PUID`·`BACKEND_PGID`와
[실행 스크립트](../scripts/compose.sh)가 내보내는 `PUID`·`PGID`는 현재 메인 Compose가
참조하지 않습니다. 권한 오류는 실제 계정의 폴더 접근 권한부터 확인합니다.

### 서버 주소와 인증

| 대상 | 입력 예시 | Backend가 호출할 경로 |
| --- | --- | --- |
| Hybrid | `http://transcriber-host:8100` | `/readyz`, `/v1/transcriptions` |
| WhisperJAV | `http://transcriber-host:8101` | 위와 동일 |
| OpenAI 호환 번역 서버 | `http://model-host:1234/v1` | 입력 주소 뒤에 `/models`, `/chat/completions` |
| Ollama 제어 | `http://host.docker.internal:11434` | `/api/ps`, `/api/generate` |
| Prometheus | `http://prometheus:9090` | `/api/v1/query` |

URL은 **Backend 컨테이너에서 도달 가능한 주소**를 씁니다. 컨테이너의 `localhost`는
자기 자신입니다. 같은 Docker 호스트에 게시한 포트는 Backend에 등록된
`host.docker.internal`을 사용할 수 있습니다. 별도 프로젝트의 서비스명은 공통
네트워크에 연결됐을 때만 사용합니다. 서버 URL에 계정, 토큰, 쿼리, fragment를 넣지 마세요.

전사 서버는 `STT_API_TOKEN`이 비면 인증 없이 요청을 받습니다. 설정했다면 기본 서버는
메인 환경 또는 저장된 토큰, 추가 서버는 각 서버의 토큰이 일치해야 합니다.
`/healthz`와 `/readyz`는 인증 없이 응답하므로 연결 점검이 성공해도 작업 요청에서
401이 발생할 수 있습니다. Web 자체에는 사용자 로그인이 없습니다. 프록시와 네트워크에서
접근을 제한하고 실제 토큰과 원문이 들어가는 DB·백업·진단 파일도 보호하세요.

## Transcriber와 요청 옵션

[전사 이미지](../Dockerfile.model-runtime)는 프로필별로 `STT_ENABLED_BACKENDS`를 고정합니다.
두 프로필은 컨테이너 내부에서 모두 8100을 사용합니다.

| 항목 | Hybrid | WhisperJAV |
| --- | --- | --- |
| 서비스와 프로필 | `hybrid` | `whisperjav` |
| 게시 주소 | `HYBRID_BIND_ADDRESS`, `HYBRID_PORT`. 기본 `0.0.0.0:8100` | `WHISPERJAV_BIND_ADDRESS`, `WHISPERJAV_PORT`. 기본 `0.0.0.0:8101` |
| 서버 식별자와 표시 이름 | `HYBRID_TRANSCRIBER_ID`, `HYBRID_TRANSCRIBER_NAME` | `WHISPERJAV_TRANSCRIBER_ID`, `WHISPERJAV_TRANSCRIBER_NAME` |
| 이미지 | `TRANSCRIBER_HYBRID_IMAGE` | `TRANSCRIBER_WHISPERJAV_IMAGE` |
| 필요한 모델 환경 | `WHISPERX_PYTHON`, `KOTOBA_PYTHON`, `OWSM_PYTHON` | `WHISPERJAV_PYTHON`, `WHISPERX_PYTHON` |
| 상태 볼륨 | `hybrid-state` | `whisperjav-state` |

두 포트 모두 기본적으로 모든 인터페이스에 게시됩니다. Backend가 접근할 주소로
바인딩 범위를 줄이고 다른 호스트에서는 접근하지 못하도록 제한하세요.

| 공통 변수 | 기본값과 역할 |
| --- | --- |
| `TRANSCRIBER_PROJECT_NAME` | `stt-transcribers`. 프로젝트명을 바꾸면 기본 상태 볼륨 이름도 달라짐 |
| `TRANSCRIBER_PUID`, `TRANSCRIBER_PGID` | 각각 `1000`. 빌드와 실행에 모두 사용. 작업·캐시 폴더 쓰기 권한 필요 |
| `HF_TOKEN` | 필수. 모델 사용 조건을 승인한 계정의 읽기 토큰을 실행 시에만 전달 |
| `STT_API_TOKEN` | 선택. 전사 작업 API의 Bearer 인증 |
| `STT_DEVICE`, `STT_DIARIZATION_DEVICE` | Compose 기본 `cuda`, `cuda`. GPU 예약과 장치 확인 필요 |
| `NVIDIA_VISIBLE_DEVICES` | `all`. Compose 자체도 NVIDIA GPU를 요청함 |
| `STT_BATCH_SIZE`, `WHISPERX_BATCH_SIZE` | Kotoba와 WhisperX 기본 배치. Compose에서 각각 `8` |
| `STT_THREADS` | Compose 기본 `8`. 양수. 호스트에서 비우면 프레임워크 기본값 |
| `WHISPERX_MODEL`, `WHISPERX_LANGUAGE`, `WHISPERX_COMPUTE_TYPE` | `large-v3`, `ja`, `float16` |
| `STT_MODEL_IDLE_TIMEOUT_SECONDS` | `900`. 상주 Kotoba 파이프라인의 유휴 해제 시간. `0`은 큐가 비면 해제, 음수는 유지. 별도 프로세스는 종료 시 자원 반환 |

`GET /readyz`는 장치와 해당 모델 환경의 Python 경로를 검사합니다. 여러 방식을
활성화한 호스트는 하나만 준비되어도 200을 반환할 수 있으므로 `backends`에서
요청할 방식의 `status`까지 확인합니다. 첫 모델 다운로드와 실제 추론 성공 여부는
별도입니다.

### 작업별 전사 옵션

[Backend의 정규화](../src/stt_to_subtitle/orchestrator.py)와
[옵션 검증](../src/stt_to_subtitle/stt_options.py)을 거칩니다.
다음은 `POST /api/v1/jobs` 본문 중 `options`에 넣는 예시입니다.
원본의 90초 지점부터 30초만 추출합니다. 일부 구간도 같은 원본의 작업으로 기록됩니다.

```json
{
  "backend": "hybrid",
  "audio_stream": 0,
  "start_seconds": 90,
  "duration_seconds": 30,
  "min_speakers": 1,
  "max_speakers": 3,
  "hybrid_rescue": {"rescue_scope": "windows"}
}
```

- `audio_stream`은 0부터 세는 오디오 트랙 번호입니다. `start_seconds`는 0 이상,
  `duration_seconds`는 양수입니다. Backend는 생략 또는 0이면 끝까지 추출합니다.
- `num_speakers`로 화자 수를 고정하거나 `min_speakers`·`max_speakers`로 범위를
  제한합니다. 모두 1 이상이며 고정값과 범위는 함께 쓸 수 없습니다.
- 두 방식 모두 `noise_filter=true`가 필요합니다. `batch_size`는 Hybrid에서만 받습니다.
- **Hybrid**의 `hybrid_rescue` 기본값은 `rescue_scope=windows`, `window_padding_sec=5`,
  `kotoba_chunk_length_seconds=15`, `whisperx_chunk_length_seconds=30`(최대 30),
  `stable_ts_regroup_enabled=true`입니다. 길이는 이 하위 옵션으로 지정합니다.
  `rescue_scope=full`은 재전사가 필요할 때 전체 WAV를 다시 처리합니다.
  `repetition_policy`는 `flag`만 허용하며 `repetition_min_count`는 기본 8, 최소 2입니다.
- **OWSM**의 `owsm_audit` 기본값은 `window_seconds=30`, `overlap_seconds=5`,
  `minimum_extra_characters=20`, `minimum_length_ratio=1.35`입니다. 겹침 길이는
  창보다 짧아야 합니다.
- **WhisperJAV**는 `backend=whisperjav`와 `whisperjav` 하위 옵션을 사용합니다.
  `anime_max_group_duration_seconds`는 기본 2초, `qwen_max_group_duration_seconds`는
  3초이며 각각 0.5~30초입니다. Hybrid 전용 옵션은 함께 보내지 마세요.
- **자막 분할**은 `subtitle_segmentation`에서 조정합니다. Hybrid 기본 재분할은
  공백 1.5초·길이 8초·80자·문장 경계(`sentence`), 일반 기본값은
  0.8초·8초·36자·구두점 경계(`all`)입니다. `punctuation_boundary_mode=none`으로
  구두점 기준을 해제할 수 있습니다.

## 번역과 외부 모델

[번역 그룹](../src/stt_to_subtitle/translation_routing.py)은 1차 `draft`와 2차 `review`로
분리됩니다. 같은 서버를 두 단계에서 쓸 때도 두 그룹의 주소·사용 여부·선택 모델을
각각 확인합니다. **확인**을 눌렀을 때 모델이 하나면 자동 선택됩니다. 여러 개면 기존
선택이 목록에 남아 있는지 확인하고 없으면 직접 선택합니다.

| 메인 Compose 변수 | 기본값과 역할 |
| --- | --- |
| `TRANSLATION_BUILTIN_NAME`, `TRANSLATION_BUILTIN_BASE_URL`, `TRANSLATION_BUILTIN_TOKEN` | `기본 서버`, 빈 주소, 빈 토큰. 초기 등록값 |
| `TRANSLATION_BUILTIN_CAPACITY` | `1`, 범위 1~8. 새 기본 서버는 동시 작업 1개와 이 값만큼의 작업당 워커로 초기화 |
| `TRANSLATION_BUILTIN_DRAFT_ENABLED`, `TRANSLATION_BUILTIN_REVIEW_ENABLED` | 각각 `true`, `false` |
| `TRANSLATION_BUILTIN_DRAFT_BATCH_PREFERRED`, `TRANSLATION_BUILTIN_REVIEW_BATCH_PREFERRED` | 모두 `false`. 그룹마다 활성 서버 하나를 일괄 처리 우선으로 지정 가능 |
| `TRANSLATION_CONNECT_TIMEOUT_SECONDS`, `TRANSLATION_READ_TIMEOUT_SECONDS` | 연결 10초, 응답 600초. 모델 목록 점검은 읽기 30초 |
| `TRANSLATION_BATCH_SEGMENTS`, `TRANSLATION_BATCH_CHARACTERS` | 로컬 번역 기본 30구간·6,000자. 모두 양수 |

한 건을 선택하면 `live`, 여러 건이면 `batch`입니다. 일괄 처리 우선 서버를
사용할 수 없으면 다른 가용 서버로 배정될 수 있습니다. 로컬 서버의 **Thinking**을 끄면
`reasoning_effort=none`을 보내고, 켜면 이 필드를 생략합니다.

### 외부 모델 API 키

**설정 → 외부 모델**에서 OpenRouter(`openrouter`) 또는 Venice AI(`venice`)를 선택합니다.
외부 모델로 1차 번역을 하면 원문과 주변 문맥을, 2차 번역을 하면 1차 번역도 함께 전송합니다.
별도의 외부 검토를 요청하면 원문과 두 번역을 전송합니다. 전사 오탐 검토와 프롬프트 생성·개선도
선택한 기능에 따라 원문이나 수정 기록을 전송합니다. 번역 서버 자동 배정에는 이 설정이 필요 없습니다.

1. Venice AI는 [API 설정](https://venice.ai/settings/api)에서 [Inference 키](https://docs.venice.ai/guides/getting-started/managing-api-keys)를
   발급합니다. 각 제공자의 API 키 입력란에 해당 키를 넣고 **저장 및 연결 점검**을 누릅니다.
2. Venice는 [키 사용 가능 여부](https://docs.venice.ai/api-reference/endpoint/api_keys/rate_limits)를 확인하고
   [텍스트 모델 목록](https://docs.venice.ai/api-reference/endpoint/models/list)에서 JSON 스키마를 지원하는 모델을 표시합니다.
   별도 [클라이언트 암호화](https://docs.venice.ai/guides/features/tee-e2ee-models)가 필요한 E2EE 모델은 제외합니다.
   연결 점검으로 번역을 요청하지 않습니다.
3. **사용 모델**에서 모델을 선택합니다. 작업 목록이나 상세의 **1차 번역 모델**, **2차 번역 모델**,
   **외부 검토 모델**에서 각각 선택할 수 있습니다. Venice [채팅 요청](https://docs.venice.ai/api-reference/endpoint/chat/completions)은
   `https://api.venice.ai/api/v1/chat/completions`로 보내며 Venice 기본 시스템 지침 추가를 끕니다.

#### OpenRouter 제공 업체와 ZDR

**설정 → 외부 모델 → OpenRouter 요청 설정**에서 제공 업체와 **ZDR 요청 적용**을 선택하고
**요청 설정 저장**을 누릅니다. API 키를 다시 입력할 필요는 없습니다.

- 기본은 자동 배정이며 ZDR은 새 설치에서 꺼져 있습니다. 업체를 지정하면
  [제공 업체 지정 규칙](https://openrouter.ai/docs/guides/routing/provider-selection)에 따라
  `provider.only`와 `allow_fallbacks=false`를 전송합니다. 고정한 업체가 응답하지 않으면 해당 작업이 중단됩니다.
- 모델을 바꾸면 기본 업체 고정은 해제되고 ZDR 설정은 유지됩니다. 작업 목록과 상세에서
  1차·2차 시작 시 업체를 따로 지정할 수 있습니다. 전사 오탐 검토는 자체 모델과 업체를 고정합니다.
- ZDR을 켜면 OpenRouter로 보내는 1차·2차, 외부 검토, 전사 오탐 검토, 프롬프트 작성·개선에
  `provider.zdr=true`를 적용합니다. 이미 시작한 요청에는 소급되지 않습니다.
  ZDR을 켠 상태에서 등록한 번역과 외부 검토는 대기 중 설정을 꺼도 요청 조건을 유지합니다.
- 제공 업체 목록은 선택한 모델의 구조화 출력 지원 경로와 [ZDR 목록](https://openrouter.ai/docs/api/api-reference/endpoints/list-endpoints-zdr)을
  모델 ID와 엔드포인트 태그로 대조합니다. ZDR을 켜면 수동 선택 목록에서 안전 목적 보관 경로와 확인되지 않은 경로를 제외합니다.
  자동 배정 및 실제 요청은 [OpenRouter 정책](https://openrouter.ai/docs/guides/features/zdr)과 계정 규칙을 따릅니다.
  안전 목적 보관도 제외하려면 [개인정보 설정](https://openrouter.ai/settings/privacy)에서 해당 모델 그룹을
  **ZDR only**로 설정하세요. ZDR은 앱의 로컬 작업 이력과 검토 기록 보관 기간을 바꾸지 않습니다.

| Backend 요청 | 동작 |
| --- | --- |
| `GET /api/v1/settings/external-models/openrouter/providers?model=org/model` | 등록된 모델의 제공 업체별 `tag`, `name`, `zdr`, `safety_retention`을 조회합니다. ZDR 지원 여부를 확인하지 못하면 `zdr`은 `null`입니다. |
| `PUT /api/v1/settings/external-models/openrouter/routing` | `{"model":"org/model","upstream_provider":null,"zdr":true}`로 자동 배정과 ZDR을 설정합니다. 고정하려면 `null` 대신 목록의 `tag`를 보냅니다. |
| `PUT /api/v1/settings/external-models/{provider}` | `credential`에 키를 전달합니다. 생략하면 기존 키를 유지하고 `clear_credential=true`는 키를 지웁니다. 저장 후 상태는 `unchecked`입니다. |
| `POST /api/v1/settings/external-models/{provider}/probe` | 인증과 모델 목록을 갱신합니다. 성공하면 `ready`이며 기존 선택 모델이 목록에 남아 있으면 유지합니다. |
| `PUT /api/v1/settings/external-models/{provider}/model` | `model`에 조회한 모델 ID를 지정합니다. |
| `GET /api/v1/settings/external-models` | 저장한 설정과 상태를 조회합니다. 키는 `credential_configured`로 등록 여부만 표시합니다. |

키는 Backend 상태 DB에 저장하므로 볼륨과 백업에 대한 접근을 제한합니다. API 주소는
제공자별로 고정되어 있습니다. DB 이전 버전 66은 기존 OpenRouter 프로필과 작업 이력을
보존하고 지원 종료된 제공자의 DB 인증 정보를 제거합니다. DB 밖의 기존 인증 파일이나
제공자 계정의 접근 권한은 변경하지 않습니다.

- 외부 모델을 선택한 새 번역·검토 작업은 120구간·24,000자·최대 출력 16,384토큰입니다.
- OpenRouter로 1차·2차 번역을 요청하거나 번역·외부 검토를 다시 시작할 때 `upstream_provider`를 지정하면 해당 제공자로 고정합니다.
  OpenRouter **전사 오탐 검토**에는 이 값이 필수입니다. 자동 검토는 초기 비활성입니다.
- 프롬프트 카테고리의 두 지시문은 함께 버전 관리합니다. `prompt_category_id`에
  카테고리 ID만 주면 활성 버전, `카테고리ID@리비전ID`를 주면 과거 버전을 선택합니다.
  보관한 카테고리는 새 작업에 사용할 수 없습니다.

**설정 → 폴더 경로 단축 표기**는 `library/{series}/{season}`을 `{series}/{season}`으로
표시하는 식으로 사용합니다. 원본 패턴에는 변수가 하나 이상 있어야 하며 표시 패턴에는
원본에 있는 변수만 씁니다. 폴더 이동이나 작업 경로 변경은 일어나지 않습니다.

## 공유 GPU와 동시성

**같은 GPU를 공유하는 전사·번역 서버는 같은 GPU 공유 그룹에 등록하세요.**
독립 GPU는 다른 그룹명을 사용합니다. 기본 그룹은 `local-gpu`입니다.
전사 서버의 그룹명은 영문자 또는 숫자로 시작하는 1~80자로 영숫자와 `.`, `_`, `-`를 허용합니다.

- 전사 서버 `capacity`는 Backend가 서버에 배정할 작업 수입니다. 기본 서버는 1,
  추가 서버는 1~8입니다. 기본 이미지의 전사 워커는 한 번에 한 건을 처리하므로
  배정 수를 높여도 단일 서버의 모델 추론이 병렬화되지는 않습니다.
- 번역 서버는 `capacity`(동시 작품 수)와 `workers_per_job`(작품당 병렬 요청 수)을
  1~8로 설정합니다. `2 × 3`이면 두 작품에 각각 최대 3개씩 요청합니다. 로컬 독립
  작업은 단계별 최대 8건이며, 서로 다른 단계가 같은 호스트를 점유하면 배정이 제한됩니다.
  외부 모델은 1차, 2차, 외부 검토에 각각 한 건씩 동시 배정합니다. 이 한도는 OpenRouter와 Venice가
  단계별로 공유합니다. 한 작업 안의 배치는 순서대로 처리하며 번역 서버의 작업 용량을 사용하지 않습니다.
- [그룹 제한](../src/stt_to_subtitle/resource_groups.py)은 Backend 프로세스 내부에 적용됩니다.
  그룹의 요청 한도는 활성 서버별 용량(번역은 두 설정의 곱) 중 최댓값입니다.
  전사는 같은 그룹의 번역 요청이 끝나야 진입하며, 전사끼리의 동시 예약은 활성
  전사 서버들의 `capacity` 중 최솟값까지 허용합니다. 한 GPU에서 직렬 전사하려면 1을 유지합니다.

### Ollama와 메모리를 함께 쓸 때

| 조건 | 전사 직전과 진행 중 동작 |
| --- | --- |
| 관련 변수 모두 비움 | Backend의 공유 그룹 제한만 적용 |
| `TRANSLATION_STT_HARD_BREAKER_HOSTS`만 설정 | **기본 전사 서버** 작업 전에 일치하는 번역 호스트의 새 요청을 막고 진행 요청을 기다린 뒤 해당 Ollama의 **모든 로드 모델**을 언로드 |
| `OLLAMA_VRAM_GUARD_BASE_URL`과 `OLLAMA_VRAM_GUARD_TARGET_MODEL` 설정 | Hybrid·WhisperJAV 전사 전 정확히 일치하는 모델만 언로드하고 재등장을 감시. 호스트 목록도 지정하면 해당 번역 요청부터 차단·대기 |

호스트 목록은 스킴·포트·경로 없이 호스트명 또는 IP를 쉼표로 구분합니다.
목록만 쓰는 방식은 해당 번역 서버가 Ollama 제어 API를 제공해야 합니다.
대기 한도 `TRANSLATION_STT_HARD_BREAKER_TIMEOUT_SECONDS`는 기본 600초입니다.

[VRAM 보호](../src/stt_to_subtitle/ollama_vram_guard.py)는 경로 없는 Ollama 기본 URL과
태그까지 일치하는 모델명이 필요합니다. URL만 지정하면 Backend 설정 검증이 실패합니다.
`OLLAMA_VRAM_GUARD_DRAIN_TIMEOUT_SECONDS`(600초)는 요청 종료와 모델 해제 대기에,
`OLLAMA_VRAM_GUARD_POLL_INTERVAL_SECONDS`(1초)는 감시 주기에,
`OLLAMA_VRAM_GUARD_REQUEST_TIMEOUT_SECONDS`(30초)는 개별 요청에 적용됩니다.
모두 양수입니다. 외부에서 모델을 다시 로드하거나 상태 확인에 실패하면 전사 중단을
요청할 수 있습니다. 차단된 작업은 `reason_code=vram_busy`와 이벤트를 확인한 뒤 재시도하세요.

## 저장 위치와 백업

| 소유 서비스 | 실제 위치 | 내용 |
| --- | --- | --- |
| Backend | `backend-data`의 `/var/lib/stt-data/state` | `jobs.sqlite3`, 전사 서버·프롬프트·외부 인증, `transcript-review-settings.json`, `subtitle-publications/` 게시 기록 |
| Backend | `backend-data`의 `/var/lib/stt-data/translation` | `translation-draft-servers.sqlite3`, `translation-review-servers.sqlite3` |
| Backend | `backend-data`의 `/var/lib/stt-data/work/{job_id}` | 아래 작업별 결과 |
| Backend | `/var/lib/stt-audio/{job_id}/audio-revisions/{revision_id}/audio.16k.wav` | `TRANSCRIPTION_AUDIO_PATH`에 보존하는 추출 음성 |
| Backend | `/media` | `MEDIA_PATH`의 원본과 게시된 `*.ko.srt`·`*.ko.ass` |
| 각 Transcriber | `STT_STATE_DIR=/var/lib/transcriber/state` | 프로필별 named volume에 `jobs.sqlite3`와 `results/` 저장 |
| 각 Transcriber | `STT_WORK_DIR=/var/lib/transcriber/work`, `/models` | 각각 업로드한 WAV, 모델 캐시. **프로필별 호스트 bind 경로** |

전사 서버의 작업·모델 호스트 경로는 [Compose의 각 서비스 volumes](../compose.transcribers.yaml)에
직접 지정돼 있습니다. 배포 전에 해당 두 경로와 권한을 확인하세요. 새 위치를 쓰면
기존 캐시와 업로드를 찾을 수 없으므로 경로를 바꿀 때도 데이터를 보존합니다.

```text
work/{job_id}/
├── transcript-revisions/{revision_id}/{stem}_translate.json
├── transcript-reviews/{review_id}/
│   ├── source.json
│   ├── review.json
│   └── debug/
├── translation-generations/{generation_id}.json
└── subtitle-generations/
    ├── {generation_id}.srt
    └── {generation_id}.ass
```

`_translate.json`은 일본어 전사입니다. 번역과 자막은 각자 다른 버전 ID를 사용합니다.
검토의 `debug/`에는 요청·응답 원문과 진단 기록이 포함될 수 있습니다.
전사 서버의 `STT_DEBUG_ARTIFACTS` 설정과 별도로 생성됩니다.

- 백업 전 작업을 멈추고 DB와 참조 파일을 같은 시점에 보존합니다. 실행 중인 SQLite는
  온라인 백업을 사용합니다. `docker compose down -v`는 저장한 볼륨을 삭제합니다.
- [기존 bind 데이터 이관](../README.md#기존-bind-배포에서-업그레이드)은 새 Backend를
  처음 기동하기 전에 합니다. [이관 도구](../src/stt_to_subtitle/storage_migration.py)는
  이미 존재하는 정상 SQLite 대상을 그대로 사용하며 원본과 내용을 병합하지 않습니다.
  완료 시 `storage-migration.json`의 파일 건수와 `sqlite_integrity`를 확인합니다.
- `stt-check-migrations <jobs.sqlite3 경로>`는 임시 복사본에서 작업 DB 스키마 이전을
  검증합니다. [기존 대기 초벌 작업 분리 스크립트](../scripts/migrate_legacy_waiting_drafts.py)는
  구형 `full` 작업 전용입니다. 일반 배포에는 필요하지 않습니다.
- `GET /api/v1/settings/artifacts/audit?minimum_age_days=7`은 Backend 작업 폴더와
  [DB 참조 목록](../src/stt_to_subtitle/job_store.py)을 대조합니다. 정리 API는 같은 기간과
  최신 `cleanup_token`을 요구합니다. 전사 경로가 등록된 작업의 `transcript-reviews/`
  아래 보고서·원문·진단 파일은 보호됩니다. 삭제한 작업의 검토 파일은 정리 대상이 될 수 있습니다.

## 상태 점검

```bash
./scripts/compose.sh --env-file .env.compose ps
./scripts/compose.sh --env-file .env.compose exec -T backend \
  python -c 'from urllib.request import urlopen; print(urlopen("http://127.0.0.1:8080/readyz", timeout=5).read().decode())'
./scripts/compose.sh -f compose.transcribers.yaml \
  --env-file .env.transcribers --profile hybrid ps
# 전사 호스트에서 기본 게시 주소와 포트를 사용할 때
curl -fsS http://127.0.0.1:8100/readyz
```

| 증상 | 확인 순서 |
| --- | --- |
| 화면은 열리나 API가 502 반환 | Web `/healthz`는 자체 상태만 확인합니다. `BACKEND_ORIGIN`, 앱 네트워크, Backend `/readyz`를 확인합니다. |
| Backend가 준비됐으나 전사 불가 | Backend `/readyz`는 미디어·상태·작업·오디오 디렉터리 존재만 검사합니다. `GET /api/v1/transcribers`에서 `enabled`, `backends`, `available_slots`를 확인합니다. |
| 전사 서버가 503 반환 | `reason`과 모델별 `reason`, GPU 할당, Python 경로를 확인합니다. `HF_TOKEN` 설정 여부와 실제 모델 접근 권한도 구분합니다. |
| 1차 번역이 시작되지 않음 | [완료된 전사본](workflow.md#1차-번역의-시작-조건)과 `draft` 그룹의 활성 서버 또는 직접 선택한 외부 모델의 인증 상태를 확인합니다. |
| 2차 번역이 시작되지 않음 | 1차의 최신 버전이 완료됐는지, `review` 그룹의 활성 서버 또는 직접 선택한 외부 모델이 사용 가능한지 확인합니다. |
| 외부 검토가 시작되지 않음 | 해당 1차와 2차 결과가 모두 남아 있는지, 외부 제공자의 인증과 선택 모델이 유효한지 확인합니다. |
| 완료했으나 파일이 그대로임 | [게시 조건](workflow.md#언제-파일이-바뀌는가), 작업 상세의 자막 버전과 이벤트, 미디어 폴더 쓰기 권한을 확인합니다. |
| 게시한 자막이 보이지 않음 | [미디어의 자막 상태](workflow.md#미디어에서-작업과-게시-상태-확인하기)에서 **자막 누락**을 선택하고 파트별로 빠진 형식과 게시 작업을 확인합니다. 재게시하면 남아 있는 파일도 교체됩니다. |
| GPU 지표가 없음 | `GPU_PROMETHEUS_URL`, 선택적 `GPU_PROMETHEUS_TOKEN`, `GET /api/v1/operations/gpu`를 확인합니다. 캐시 `GPU_METRICS_REFRESH_SECONDS`는 10초, 요청 제한 `GPU_METRICS_TIMEOUT_SECONDS`는 3초입니다. |

대시보드와 통계에 쓰는 API는 `GET /api/v1/dashboard`, `GET /api/v1/operations/metrics`,
`GET /api/v1/operations/metrics/media-durations`입니다. Prometheus 수집 경로는
`/api/v1/operations/metrics/prometheus`이며 DB 점검은 `GET /api/v1/operations/database-integrity`입니다.

## 호스트 실행과 CLI

[Python 진입점](../pyproject.toml)은 Python 3.11을 사용합니다. 패키지 자체의
`dependencies`는 비어 있으므로 용도에 따라 `requirements-*.txt`와 시스템 도구를 준비합니다.

| 명령 | 준비 사항과 범위 |
| --- | --- |
| `stt-backend` | `requirements-backend.txt`와 FFmpeg·ffprobe. 기본 `BACKEND_HOST=0.0.0.0`, `BACKEND_PORT=8080` |
| `stt-transcriber` | `requirements-api.txt`와 각 방식의 격리 모델 환경. `stt-runtime`, `stt-api`도 같은 진입점 |
| `stt-transcribe` | Kotoba·Pyannote와 FFmpeg를 사용하는 단일 파일 CPU 전사. 웹 작업, 번역, 자막 게시 단계는 실행하지 않음 |
| `stt-check-migrations` | 작업 DB 복사본의 마이그레이션과 무결성 점검 |

Backend를 직접 실행할 때 `MEDIA_ROOT` 기본값은 `/media`, `BACKEND_STATE_DIR`는
`/var/lib/stt`입니다. `BACKEND_WORK_DIR`는 상태 폴더의 `jobs`, `BACKEND_AUDIO_DIR`는
작업 폴더, `TRANSLATION_STATE_DIR`는 상태 폴더의 `translation`이 기본입니다.
`BACKEND_MAXIMUM_LISTED_FILES` 기본값은 `5000`입니다.

[호스트 전사 실행 안내](../scripts/stt-runtime/README.md)를 참고하세요. 예제의
`mps`는 현재 Hybrid와 WhisperJAV의 준비 검사에서 거부됩니다. 호스트 전사 API의
`STT_HOST`·`STT_PORT` 기본값은 `0.0.0.0`·`8100`이며 `STT_MAX_UPLOAD_BYTES`는
WAV 한 개당 기본 2 GiB입니다. `STT_PROGRESS_INTERVAL_SECONDS`는 기본 30초,
`STT_CHUNK_PROGRESS_EVERY`는 10 또는 100, `STT_NOISE_FILTER_TRIGGER_LEVEL`은
기본 7.0입니다. `STT_DEBUG_ARTIFACTS=true`이면 `STT_DEBUG_ARTIFACTS_DIR` 또는
상태 폴더의 `artifacts`에 민감한 전사 내용이 기록될 수 있습니다.

독립 CLI는 `HF_TOKEN`을 실행 환경에 설정한 뒤 사용합니다. 기본 출력 폴더는
`/output`입니다. 아래 명령은 `./output`에 `sample.16k.wav`, `sample.stt.json`,
`sample.stt.txt`를 생성합니다. 같은 이름으로 다시 실행하면 기존 파일을 교체합니다.

```bash
stt-transcribe ./media/sample.mkv --output-dir ./output \
  --audio-stream 0 --start-seconds 90 --duration-seconds 30
```
