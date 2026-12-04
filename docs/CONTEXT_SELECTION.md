# 근거 선택과 예산
CLI·웹 서버·Python 생성자에서 기본 활성화한다. 기존 실행 명령을 그대로 사용할 수 있다. `--no-context-selection` 또는 Python의 `Selection(enabled=False)`로 비활성화하여 이전 방식으로 복귀한다. `--context-selection`은 명시적 활성화 옵션으로 유지한다. 예산 조정 예시는 `--top-k 12 --context-max-sources 8 --context-max-chars 12000`이다. top-k는 기존 검색 상한(1~20), max-sources는 최종 상한이다. 두 값을 채울 필요는 없다. 필터와 검색 서버는 그대로 사용한다.

식별자가 일치한 근거를 우선하되, 식별자가 없다는 이유만으로 다른 의미 검색 결과를 제외하지 않는다. 조건·선행 절차가 별도 청크에 있을 수 있기 때문이다. 검색 순위는 RAG의 기존 점수를 반영하며 식별자 일치 수와 exact_score를 우선할 수 있다. 같은 위치·개정의 동일 본문은 중복 전달하지 않는다. 일반 질문의 동일 깊이 Markdown 절에서 관련 절과 조건·주의 절을 발췌한다. 명시적인 절 간 참조나 Markdown 참조 링크가 있으면 압축하지 않는다. 복합 작업, 코드, PDF, 불분명한 구조는 통째로 유지한다. 예산을 넘는 블록은 생략하며 인용 ID는 다시 부여하지 않는다. 단어 불일치나 암묵적인 절 간 참조로 중요한 내용이 빠질 가능성은 남는다.

예산에는 실제 메시지 본문(이력·질문·전문 Agent 지침·선행 결과 포함)을 계산한다. 기존 evidence_character_budget도 독립적인 근거 상한으로 적용한다. 모델과 일치하는 대화 템플릿 토큰 계산 함수가 있다면 Python 생성자 count_prompt_tokens(messages)와 Selection(max_tokens=...)를 주입한다. CLI 기본은 문자 기준이며 메시지 봉투·C/M 추가 문맥은 계산하지 않는다. 검색 결과에 사용 가능한 본문이 없을 때만 no_evidence로 응답한다. 본문이 있으나 예산에 들어가지 못하면 ContextBudgetExceeded로 작업을 실패 처리하여 검색 실패와 구분한다. 검색을 생략하는 auto 모드도 실제 LLM 호출 직전에 예산을 검사한다. 이력·프로젝트 메모리를 줄이거나 현장 모델/C/M 한도에 맞춰 예산을 조정한 뒤 재시도한다. 질문이나 확정된 결정을 임의로 잘라내지 않는다.

validated 및 failed 체크포인트의 context_metrics 및 서버 INFO 로그: 후보 ID·개수, 기존 bounded_sources 대비 선택 후 근거 문자 수, 검색/선택 ms, 호출별 role·실제 전달 ID·메시지 문자 수·경과 ms·백엔드 보고 prompt_tokens(없으면 null). 성공 로그 server_elapsed_ms는 A/O 실행 시간이며 HTTP 대기열·UI 폴링은 포함하지 않는다. 본문은 이 진단에 남기지 않는다.

테스트: tests/test_context_selection.py의 같은 질문/검색 결과/모의 C/M A/B에서 근거 3→2, 근거 2613→147자, 전체 메시지 3096→630자(약 79.7% 감소). 보조 의미 검색 근거를 유지하도록 보완한 결과이다. 이 예시는 중복과 무관 절이 많은 경우이며 운영 평균이 아니다. 현장에서는 같은 모델·인덱스·질문·출력 한도에서 설정만 바꾸고, 질문별 기대 파일/페이지/메서드 및 제외해야 하는 인용을 먼저 대조한다. 다음으로 실제 prompt_tokens와 llama.cpp prompt evaluation/generation 시간, A/O 호출별 및 전체 시간을 비교한다. 비교 중 캐시와 동시 부하 조건을 통제한다.
