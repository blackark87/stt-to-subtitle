# 호스트 전사 API

이 폴더는 `scripts/create_stt_runtime.py`가 저장소 밖으로 내보내는 실행 환경의
설치·시작 안내입니다. 웹 앱이 사용할 수 있는 전사 방식은 Hybrid와 WhisperJAV입니다.
일반적인 CUDA 배포에는 저장소의 `compose.transcribers.yaml`과
`Dockerfile.model-runtime`을 사용하세요.

**호스트에서 별도 준비가 필요합니다.** `setup.sh`는 공통 API와 Kotoba 환경만
설치합니다. 현재 API는 두 방식 모두 WhisperX를 요구하고, 전사 또는 화자 분리
장치가 `mps`이면 준비 검사에서 거부합니다. 예제의 `STT_DEVICE=mps`와
`STT_DIARIZATION_DEVICE=cpu` 조합만으로는 웹 전사 작업을 처리할 수 없습니다.

## 1. 실행 폴더 만들기

원본 저장소 루트에서 Python 3.11을 사용해 비어 있는 외부 폴더로 내보냅니다.
설치에 Git, FFmpeg, libsndfile, PortAudio가 필요합니다.

```bash
python3.11 scripts/create_stt_runtime.py ../stt-runtime
cd ../stt-runtime
chmod u+x setup.sh run.sh scripts/run-stt-runtime.sh
./setup.sh
```

`setup.sh`는 `.venv-stt`에 의존성을 설치하고 `.env`가 없으면 권한 600으로
생성합니다. Python 명령 이름이 다르면 `STT_BOOTSTRAP_PYTHON`에 Python 3.11 실행
파일 경로를 지정하세요. `.env`는 셸에서 읽으므로 신뢰할 수 있는 파일만 사용합니다.

## 2. 모델과 환경변수 준비

`.env`의 `HF_TOKEN` 예시 값을 모델 사용 권한이 있는 읽기 토큰으로 교체합니다.
`STT_API_TOKEN`을 설정하면 Backend에 동일한 전사 서버 토큰을 등록하세요.
비워 두면 작업 API가 인증 없이 열립니다.

`STT_ENABLED_BACKENDS`에 사용할 방식을 지정합니다. 생략하면 두 방식을 모두 검사합니다.
각 항목은 해당 패키지를 설치한 **Python 실행 파일 경로**입니다.

| 방식 | 필요한 경로 | 원본 저장소의 설치 기준 |
| --- | --- | --- |
| `hybrid` | `KOTOBA_PYTHON`, `WHISPERX_PYTHON`, `OWSM_PYTHON` | `Dockerfile.model-runtime`의 `kotoba-builder`, `whisperx-builder`, `owsm-builder` |
| `whisperjav` | `WHISPERJAV_PYTHON`, `WHISPERX_PYTHON` | 같은 파일의 `whisperjav-builder`, `whisperx-builder` |

예를 들어 격리 환경을 모두 준비한 CUDA 호스트에서 Hybrid를 실행할 때는
`.env`에 다음 항목을 설정합니다. 경로는 실행 폴더 기준입니다.

```dotenv
STT_ENABLED_BACKENDS=hybrid
STT_DEVICE=cuda
STT_DIARIZATION_DEVICE=cuda
KOTOBA_PYTHON=.venv-kotoba/bin/python
WHISPERX_PYTHON=.venv-whisperx/bin/python
OWSM_PYTHON=.venv-owsm/bin/python
```

내보내기에는 모델별 추가 요구사항 파일이 모두 포함되지 않습니다. 원본 저장소의
빌드 단계에서 고정한 의존성과 stable-ts 등 추가 설치 항목을 확인하세요.
장치 이름과 실행 파일 경로를 지정해도 모델 환경이 자동 생성되지는 않습니다.

## 3. 실행과 확인

```bash
./run.sh
```

`run.sh`가 `.env`를 읽고 `src/`를 `PYTHONPATH`에 추가한 다음
`scripts/run-stt-runtime.sh`를 실행합니다. 마지막 스크립트를 단독 호출하면
환경 파일은 자동으로 로드되지 않습니다. 별도 터미널에서 기본 포트를 확인합니다.

```bash
curl -fsS http://127.0.0.1:8100/healthz
curl -sS http://127.0.0.1:8100/readyz
```

`/readyz`의 전체 `status`와 `backends`의 대상 모델 상태가 모두 `ready`인지
확인합니다. 503이면 `reason`, 장치 가용성, 격리 Python 경로를 점검합니다.
첫 실제 작업에서 모델 다운로드와 접근 권한을 확인할 수 있습니다.

- `STT_HOST`와 `STT_PORT` 기본값은 `0.0.0.0`과 `8100`입니다.
- `STT_CHUNK_PROGRESS_EVERY`는 완료 청크 10개 또는 100개마다 진행을 기록합니다.
- 두 전사 방식 모두 음성 구간 감지(`noise_filter=true`)가 필요합니다.
  Hybrid의 기본 청크 길이는 WhisperX 30초, Kotoba 15초입니다.
- `STT_STATE_DIR`(기본 `var/stt/`)에는 작업 DB와 결과, 기본 업로드 WAV가 저장됩니다. `STT_WORK_DIR`를
  지정하면 WAV는 별도 경로에 저장됩니다. `var/model-cache/`에는 Hugging Face,
  Pyannote, Torch 캐시가 저장됩니다. 디버그 기록은 민감한 원문을 포함할 수 있습니다.

## 업데이트

원본 저장소에서 `python3.11 scripts/create_stt_runtime.py ../stt-runtime --update`를
실행하면 기존에 내보낸 폴더의 소스와 실행 스크립트가 교체됩니다. 실행 폴더의
`.env`, `.venv-stt`, `var/`는 보존됩니다. 실행 권한과 의존성 변경을 다시 확인한 뒤
서버를 재시작하세요. 실행 폴더를 이동했다면 기존 가상환경에 남은 절대 경로도 점검합니다.
