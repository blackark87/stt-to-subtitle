# STT 서비스 분리 구조

## 1. 현재 결정

실행 단위는 Web/Backend와 독립 Transcriber로 분리한다.

| 프로젝트 | 서비스 | 책임 |
| --- | --- | --- |
| `compose.yaml` | `web` | Next.js UI와 `/api/v1` Backend 프록시 |
| `compose.yaml` | `backend` | 작업·설정 원장, 미디어 탐색, 오디오 추출, 전사 조정, 번역, 자막 렌더링 |
| `compose.transcribers.yaml` | `hybrid` | WhisperX·Kotoba·OWSM 기반 CUDA 전사 API |
| `compose.transcribers.yaml` | `whisperjav` | WhisperJAV 기반 CUDA 전사 API |

메인 Compose는 Web과 Backend만 실행한다. Transcriber는 별도 Compose
프로젝트와 명시적 profile로 독립 기동하며 Backend 설정에서 endpoint로
등록한다. `Dockerfile.runtime`, `Dockerfile.stt-runtime`, 기존 runtime 명칭과
CLI alias는 이전 배포 및 저장 데이터 호환을 위해 유지하지만 새 배포의 기본
경로로 사용하지 않는다.

## 2. 데이터 흐름

```mermaid
flowchart LR
    U[브라우저] --> W[Web]
    W -->|/api/v1| B[Backend]
    B --> J[(Backend SQLite)]
    B --> M[(미디어·WAV·자막)]
    B -->|WAV upload + progress/cancel| H[Hybrid Transcriber]
    B -->|WAV upload + progress/cancel| V[WhisperJAV Transcriber]
    H --> HC[(Hybrid state/cache)]
    V --> VC[(WhisperJAV state/cache)]
    B --> T[번역·검증 provider]
```

Transcriber는 NAS나 Backend 파일 경로를 직접 읽지 않는다. Backend가 추출한
WAV를 HTTP로 업로드하고, 접수한 Transcriber ID와 원격 작업 ID를 Backend
SQLite에 기록해 진행 조회·재연결·취소를 같은 endpoint로 보낸다.

## 3. 저장소와 장치 경계

| 자원 | Web | Backend | Transcriber |
| --- | --- | --- | --- |
| UI 자산 | 이미지에 포함 | 없음 | 없음 |
| 미디어 루트 | 마운트 금지 | 읽기·쓰기 | 마운트 금지 |
| Backend SQLite·작업 파일 | 마운트 금지 | 단독 소유 | 마운트 금지 |
| Transcriber state·work | 마운트 금지 | HTTP로만 접근 | 서비스별 단독 소유 |
| 모델 cache·GPU device | 금지 | 금지 | 서비스별 단독 소유 |
| provider credential | 금지 | 필요한 값만 런타임 주입 | `HF_TOKEN`·API token만 런타임 주입 |

Hybrid와 WhisperJAV는 서로 다른 state/work/model-cache volume을 사용한다.
어느 한쪽의 이미지 재빌드나 컨테이너 재생성이 다른 Transcriber의 실행 상태나
영속 데이터를 변경해서는 안 된다.

## 4. 자원 조정

Backend scheduler는 Transcriber와 번역 endpoint의 `resource_group_id` 및
capacity를 함께 적용한다. 동일 GPU를 공유하는 endpoint는 같은 resource
group과 capacity 1로 등록한다.

Ollama와 GPU를 공유하는 배포는 Backend의 선택적 VRAM guard를 사용할 수 있다.
guard는 `OLLAMA_VRAM_GUARD_BASE_URL`과 정확한 대상 모델이 모두 설정된 경우에만
Hybrid·WhisperJAV 전사에 적용된다. Backend는 신규 공유 번역 요청을 막고 기존
요청을 drain한 후 대상 모델만 언로드한다. 모델 부재를 확인한 뒤 전사를
시작하며, 전사 동안 재등장 또는 상태 확인 실패를 감시해 원격 작업을
fail-closed 방식으로 취소한다. 독립 Transcriber와 Ollama/OpenClaw 구성 자체는
수정하지 않는다.

## 5. 배포와 롤백

- Web/Backend와 Transcriber는 별도 Compose 프로젝트로 배포한다.
- Web/Backend 배포는 Backend named volume과 미디어·WAV bind를 보존한다.
- Transcriber 배포는 해당 서비스의 state/work/model-cache volume을 보존한다.
- Backend schema 변경 전 SQLite online backup 또는 정지 상태 backup을 만든다.
- Web/Backend 롤백은 이전 이미지 tag로 두 서비스만 되돌린다.
- Transcriber 롤백은 해당 서비스 이미지만 되돌리고 다른 Transcriber와 모든
  영속 volume은 유지한다.
- `depends_on`에 가용성을 의존하지 않는다. Transcriber가 없어도 Web과
  Backend는 healthy를 유지하고 작업 상태에서 unavailable을 표시한다.

## 6. 완료 기준

- 메인 Compose에 CUDA Transcriber 서비스나 GPU device가 없다.
- `compose.transcribers.yaml`의 각 profile이 독립적으로 config·기동된다.
- Web에는 미디어·DB·모델 volume이나 provider token이 없다.
- Backend에는 CUDA·모델 환경이 없고 Transcriber에는 미디어·번역·자막 렌더링
  책임이 없다.
- 기존 endpoint ID, 원격 작업 ID, SQLite 데이터와 artifact가 보존된다.
- guard 비활성 배포는 기존 dispatch와 동일하게 동작한다.
