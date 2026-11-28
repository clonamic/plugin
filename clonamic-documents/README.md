# clonamic-documents

한글(HWPX) 문서를 만들고 고치는 플러그인이다.

## 왜 만들었나

한국에서는 한글 문서를 자주 주고받는데, AI 도구로 다루기가 까다롭다. 바로 쓸 수 있는 HWPX 파일을 만들려고 만들었다.

## 기능

- HWPX: 문서를 만들고, 읽고, 글, 표, 이미지를 고친다. 예전 HWP 파일도 변환한다.

## 장점

- HWPX는 고친 뒤 구조 검증기로 파일 구조를 확인한다.

## 사용법

- Claude Code: `/plugin marketplace add clonamic/plugin` 후 `/plugin install clonamic-documents@clonamic`
- Codex: `codex plugin marketplace add clonamic/plugin` 후 `codex plugin add clonamic-documents@clonamic`
- Grok: `grok plugin install https://github.com/clonamic/plugin#clonamic-documents --trust`
- Antigravity: `git clone --depth 1 https://github.com/clonamic/plugin /tmp/clonamic-plugin && agy plugin install /tmp/clonamic-plugin/clonamic-documents`

설치한 뒤 채팅으로 요청하면 된다.

```text
이 양식 HWPX에 표 내용을 채워 줘
```

## 버전 기록

- v3.0.0: PPTX 스킬 제거
- v2.1.0: Antigravity 지원
- v2.0.0: 문서 기능을 역할별로 재구성
