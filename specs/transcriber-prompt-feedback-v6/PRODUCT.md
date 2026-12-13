# Product: Recall-First Transcription and Prompt Feedback

## Goals

- 사용자가 들리지 않은 음성을 새로 찾는 대신 과다 전사를 삭제하는
  방식으로 검수할 수 있도록 누락 우선 Hybrid를 기본값으로 제공한다.
- 전사 서비스가 로컬 Compose 구조에 종속되지 않고 독립 호스트에서도
  등록·운영되게 한다.
- 사용자의 번역 수정을 누적해 prompt 개선 후보와 회귀 근거를 제공한다.

## Behavior

- 신규 전사는 WhisperJAV 또는 Recall-Union Hybrid 중 하나를 선택한다.
  Hybrid는 WhisperX primary를 삭제하지 않고 OWSM이 찾은 Kotoba rescue를
  추가한다. 자동 의미 중복 제거는 하지 않는다.
- 전사 비교 생성·재실행 UI/API는 제공하지 않는다. 기존 비교 결과는
  일반 테스트 작업 이력과 artifact로 보존한다.
- 설정에서 독립 Transcriber endpoint를 등록·수정·비활성화·점검한다.
  Transcriber가 없어도 Web과 Backend는 정상 동작한다.
- 공유 GPU 보호가 명시적으로 설정된 배포에서는 Hybrid·WhisperJAV 전사 전에
  지정된 Ollama 모델 하나만 언로드한다. 작업은 그동안 `vram_waiting`으로
  보이고, 모델이 내려간 뒤에만 Transcriber로 전달된다.
- 보호 대상 모델이 전사 중 다시 나타나거나 Ollama 상태를 확인할 수 없으면
  원격 전사를 취소하고 작업을 재시도 가능한 `vram_busy`로 차단한다. 전사 전
  일시적인 Ollama 상태 조회·언로드 실패는 전체 drain 제한시간까지 재시도한다.
- 수기 번역 변경은 자동 피드백으로 기록되며 사용자가 개별 항목을
  제외하거나 다시 포함할 수 있다.
- 1차 수정은 translation prompt, 2차·외부검토·최종 수정은 review prompt
  개선 자료가 된다.
- 개선안은 사용자가 요청할 때만 생성한다. 현재 prompt와 후보 prompt의
  holdout 결과, 근거와 회귀를 확인한 후 `승인하고 활성화`해야 적용된다.
- 활성화는 새 immutable revision을 만들며 과거 작업 snapshot은 바꾸지
  않는다. base revision이 바뀐 오래된 후보는 승인할 수 없다.

## Success Criteria

- Recall-Union 결과가 primary와 승인된 rescue segment를 모두 보존한다.
- 같은 resource group의 전사·번역 GPU 작업은 설정 capacity를 넘지 않는다.
- 피드백과 prompt proposal은 재시작·재시도에도 중복 생성되지 않는다.
- 기존 작업, revision, generation, 테스트 플래그와 artifact가 보존된다.
- WhisperJAV 결과와 빌드 입력에는 동작 변경이 없다.
- VRAM guard를 설정하지 않은 배포의 전사·번역 동작은 기존과 동일하다.
