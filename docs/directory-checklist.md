# Anthropic Directory 제출 요건 점검표 (`agent-lane-tools`)

_점검일: 2026-12-07 (A15 반영 갱신) · 기준 CLI: `2.1.337 (Claude Code)` · 근거 1차 문서: [Plugin pre-submission checklist](https://claude.com/docs/plugins/pre-submission-checklist), [Platform support](https://claude.com/docs/plugins/platform-support), [Publish and distribute](https://code.claude.com/docs/en/plugins/publish), [Manifest reference](https://code.claude.com/docs/en/plugins/manifest-reference), [Submit your plugin](https://claude.com/docs/plugins/submit)_

---

## 1. 로컬 CLI 검증 실측 결과 (`claude plugin validate`)

A15에서 `bin/ → scripts/` 이동과 `.claude-plugin/icon.png` (`1024×1024`) 추가를 적용한 뒤 `--strict`까지 경고 0건으로 통과한다:

```text
$ claude plugin validate --strict .
-> ✔ These checks found nothing to report
-> ✔ Validation passed (exit 0)
```

*(적용 전 기록: 기존 `bin/` 폴더 및 `ICON_MISSING` 경고 2건으로 `--strict`에서 `exit 1` 실패했으나 모두 해소됨. `"network": { "hosts": [] }` 역시 `2.1.337` 정식 스키마로 통과, 다만 포털 **Validate** 및 리뷰어 단계 정책은 아래 2절 참조.)*

---

## 2. 요건별 전수 점검표

| 분류 | 공식 요건 | 포털 판정 수준 | 현재 상태 | 상세 현황 및 필요한 조치 |
|---|---|---|---|---|
| **구조** | 루트 `.claude-plugin/plugin.json` 존재 | 미충족 시 `Blocks` | **충족** | `.claude-plugin/plugin.json` 존재 |
| **구조** | 톱레벨 `bin/` 폴더 금지(Chat/Cowork용) | `--strict` 경고 / **Chat·Cowork 설치 거부 (`Can't be installed`)** | **해결 완료 (A15)** | `bin/` 제거, `scripts/lane-watch`·`scripts/safe-fallback`로 이전 + `hooks/hooks.json`·테스트·`README.md` 갱신 |
| **구조** | 훅/스크립트 경로 `${CLAUDE_PLUGIN_ROOT}` 사용, `..` 금지, 일반 파일만 커밋 | 미충족 시 `Blocks` | **충족** | `hooks/hooks.json`이 `"${CLAUDE_PLUGIN_ROOT}/scripts/lane-watch"` 사용; 심볼릭 링크·서브모듈·Git LFS 0건; `.gitattributes` 없음 |
| **구조** | OS 시스템 파일(`.DS_Store`, `Thumbs.db` 등) 및 비호환 파일명 금지 | 미충족 시 `Blocks` / `Validation stops` | **충족** | 시스템 파일 0건, 대소문자 충돌 없음, ASCII/Kebab 파일명 |
| **크기** | GitHub 아카이브 `< 50 MiB`, 압축 해제 `< 256 MiB`, `< 10,000` 항목, 파일당 `< 5 MiB`, 비이미지·비폰트 파일 `< 256 KiB`, 총 `<= 512` 파일 | 초과 시 `Stops` 또는 `Held` | **충족 (주의)** | 현재 소스 30항목(모두 `< 20 KiB`), `docs/demo.gif <= 2 MB`는 이미지 예외로 통과(`5 MiB` 미만). 단, 커밋 시 `.venv/`, `.pytest_cache/`, `.ruff_cache/` 미포함 유지 필수(`.gitignore` 확인) |
| **매니페스트** | `name`: 소문자·숫자·하이픈, `<= 64자`, `claude/anthropic/official` 미포함, 중복 불가 | 미충족 시 `Blocks` / `Held` | **충족** | `"agent-lane-tools"` (규칙 적합; 포털 **Validate**에서 기존 등록명 중복 최종 확인 필요) |
| **매니페스트** | `version`, `description`, `author.name`, `license` 설정 | 누락 시 `Warning` / `Blocks` | **충족** | `"0.1.0"`, `description`, `author.name`, `"MIT"` 기재 완료 |
| **매니페스트** | `icon` (정사각 PNG/JPEG `512~2048px`, `<= 2 MB`, SVG/WebP 불가) | `--strict` 경고 (`ICON_MISSING`) / **최초 제출 시 고정** | **해결 완료 (A15)** | `.claude-plugin/icon.png` (`1024×1024`, 알파 없음, `<= 2 MB`) 추가 완료(`validate --strict` 통과; 포털 최초 제출 전 디자인 교체 필요 시 사전 교체) |
| **매니페스트** | `displayName`, `homepage`, `repository` 및 디렉터리 URL 4종 (`documentationUrl`, `supportUrl`, `privacyPolicyUrl`, `termsOfServiceUrl`, `https://`) | 릴리스 체크권장 / 리스팅 필수 메타 | **수정 필요** | `plugin.json`에 `displayName`, `homepage`, `repository` 및 4종 URL 미기재 → GitHub 공개 URL 확정 후 추가 |
| **문서/법무** | `README.md` 코드 블록 제외 `>= 40`단어 + 실제 동작·실행·외부 전송 전수 설명 | 미충족 시 `Blocks` / 보안스캔 실패 | **충족 (보완 권장)** | 본문 `909`단어(`>= 40`). `bin/` → `scripts/` 전환 시 옵션 설명과 함께 **어떤 로컬 CLI를 호출하는지·외부 자체 서버 전송 없음**을 명확히 유지 |
| **문서/법무** | `LICENSE` 파일 또는 `plugin.json` `license` | 누락 시 `Blocks` (`License missing`) | **충족** | 루트 `LICENSE` (MIT, 1,086B) + `plugin.json "license": "MIT"` |
| **문서/법무** | 번들 이미지 표시 규칙: README에는 Markdown 문법(`![](docs/demo.gif)`)만 사용, **명령·훅·스크립트나 백틱/코드블록 안에 이미지 경로 언급 금지** | 위반 시 `Held for a reviewer` | **주의** | README에 GIF 삽입 시 일반 Markdown 이미지 문법만 사용. 훅/명령 파일에서는 이미지 경로 미참조 |
| **런타임/보안** | 비밀정보 하드코딩·`$GITHUB_TOKEN` 등 사용자 환경변수 직접 전송 금지 | 미충족 시 `Blocks` / `Held` | **충족** | 소스 전수 점검 결과 토큰 저장·송신 없음(`safe-fallback`은 사용자가 지정한 CLI 서브프로세스 실행만 수행) |
| **런타임/보안** | 훅/스크립트가 `npx`/`uvx` 미고정 버전 런처·레지스트리 설정(`.npmrc`, `uv.toml`) 호출 금지 | 미충족 시 `Blocks` / `Held` | **충족** | 패키지 런처 미사용, 표준 라이브러리(`python3`) 전용 |
| **런타임/보안** | 훅이 **단순 POSIX shell 외 파일(`python3 .../lane-watch`)**을 실행할 경우 자동 검토 보류 | **`Held for a reviewer` (`Scripts the validator couldn't follow`)** | **참고 (구조적 보류)** | 포털 자동 검사기는 단순 `.sh`만 끝까지 추적하므로 `python3`를 부르는 `Stop` 훅은 최초/갱신 버전마다 리뷰어 수동 검토(`Policy hold`) 대상이 됨(거절은 아님; 읽기 쉬운 Python 소스 공개 상태 유지 필수) |
| **컴포넌트** | `hooks/hooks.json` 유효 JSON + 최상위 `"hooks"` 객체 + 유효 이벤트/타입 + `plugin.json`에 `hooks/hooks.json` 중복 선언 안 함 | 미충족 시 `Blocks` / `Warning` | **충족** | 최상위 `"hooks": {"Stop": ...}` 구조 적합, `plugin.json` 중복 선언 없음 |
| **플랫폼 지원** | Chat / Cowork / Claude Code 지원 범위 인지 | 제출 전 확인 안내 | **확인 완료** | `Stop` 훅만 보유하므로 비통합 **Chat(웹)**에서는 훅이 무시되고 **Claude Code**·**Cowork** 중심으로 동작(제출 시 포털에서 지원 표면 확인 가능) |
| **계정/저장소** | GitHub 공개 저장소(또는 검토용 비공개+GitHub App 설치 후 공개 전환), push 권한 연결된 GitHub 계정, 유료 claude.ai 플랜(Pro/Max/Ultra 또는 Owner) | 제출 선행 조건 | **소유자/총괄 확인** | 배포·계정 연결·제출은 총괄/소유자 단계에서 실행 |

---

## 3. `bin/` 경고 해결책 (A15 적용 완료)

`claude plugin validate`와 `platform-support`가 요구하는 **`bin/` 제거 + 경로 직접 실행**을 아래 4곳에 일괄 적용했다(기존 `bin/lane-watch`, `bin/safe-fallback` 및 참조 4곳 + `record_demo.sh`):

1. **디렉터리 이동 완료**:
   - `bin/lane-watch` → `scripts/lane-watch`
   - `bin/safe-fallback` → `scripts/safe-fallback` (`bin/` 삭제)
   - *(두 파일 내부의 `sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "src"))`는 1단계 상위 `../src` 기준이므로 수정 없이 그대로 동작.)*
2. **플러그인 훅 경로 변경 완료 (`hooks/hooks.json:9`)**:
   ```json
   "command": "python3 \"${CLAUDE_PLUGIN_ROOT}/scripts/lane-watch\" stop-hook"
   ```
3. **단위 테스트·녹화 스크립트 경로 갱신 완료**:
   - `tests/test_lane_watch.py:11,184`, `tests/test_safe_fallback.py:11`, `docs/record_demo.sh:31-32` → `scripts/` 반영
4. **설치 안내 반영 완료 (`README.md:21,28,110`)**:
   - `export PATH="$PWD/scripts:$PATH"` 및 `ln -s "$PWD"/scripts/* ~/.local/bin/`, `110행` 수동 훅 예시 `/path/to/scripts/lane-watch stop-hook` 갱신 완료.

> **검증 결과**: 위 변경 + `.claude-plugin/icon.png` (`1024×1024`) 추가 후 `claude plugin validate --strict .`가 경고 `0`건(`✔ Validation passed`, `exit 0`)으로 통과했다. *(참고: 훅이 `python3`를 호출하므로 포털 제출 시 `Scripts the validator couldn't follow` 리뷰어 확인 대기가 걸릴 수 있으며, 1차 제출에서는 가독성 좋은 Python 유지 + 리뷰어 검토 수용이 합리적이다.)*
