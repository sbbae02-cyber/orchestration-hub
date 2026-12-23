# 오르카 시트 감시 워커 사용법 (`orca_sheet_worker.py`)

## 0. 한 줄 요약
- 구글 시트 작업함(`<SHEET_ID>`)의 `Tasks` 탭을 주기적으로(기본 60초) 확인해서
- **내 담당 `Status`(`for_claude`, `for_codex`, `for_antigravity` 등)인 행만** 집어 `running:<에이전트>`로 바꾸고,
- 내 PC의 에이전트 명령(`claude -p ...`, `codex exec ...` 등)을 실행해 결과를 `Reply`·`Result`에 쓰고 `done`(또는 `failed`)으로 마무리한다.
- 규약 원문은 시트의 **`Rules` 탭**에 있다. 워커는 `Id`(A)·`Task`(B)·`Category`(D)·`CreatedAt`(G) 컬럼과 다른 에이전트 담당 행은 절대 건드리지 않는다.

---

## 1. 준비물

- **Python 3.8 이상** — 기본은 표준 라이브러리만으로 동작(추가 설치 없음). gspread 방식만 `pip install gspread` 필요.
- 파일 1개: `orca_sheet_worker.py`
- 시트 연결 방법 3가지 중 **하나** (2번 항목)
- 에이전트 실행 명령 (3번 항목)

---

## 2. 시트 연결 방법 (셋 중 하나만 고르면 됨)

### 방법 A — Apps Script 웹앱 (권장 · 추가 설치·키 파일 없음)
시트 안에 붙인 확장프로그램 웹앱을 통해서만 읽고 쓰는 방식. 토큰 하나만 맞추면 된다.

1. 구글 시트에서 **확장 프로그램 → Apps Script** 를 연다.
2. 아래 `Code.gs` 내용을 붙여넣는다. (`TOKEN` 값을 아무 긴 문자열로 바꿔 둔다 — 워커의 `APPS_SCRIPT_TOKEN` 과 같은 값)
   - 기존에 쓰던 확장프로그램 코드가 따로 있으면 지우지 말고, 아래 함수들만 그대로 추가해도 된다.
3. **배포 → 새 배포 → 유형: 웹 앱** 으로 배포한다.
   - 실행: **나**
   - 액세스 권한: **모든 사용자(Anyone)** (토큰으로 보호하므로 익명 호출 허용 필요)
4. 배포 후 나온 **웹 앱 URL**(`https://script.google.com/macros/s/.../exec`)을 복사해 환경변수에 넣는다.

```bash
export APPS_SCRIPT_URL='https://script.google.com/macros/s/.../exec'
export APPS_SCRIPT_TOKEN='Code.gs의 TOKEN과 같은 값'
# Windows PowerShell이면:
# $env:APPS_SCRIPT_URL = '...'; $env:APPS_SCRIPT_TOKEN = '...'
```

> 참고: 이미 배포한 웹앱(`<APPS_SCRIPT_URL>`)에 토큰 없이 호출하면 `{"ok":false,"error":"unauthorized"}` 가 돌아온다. 위 `Code.gs`를 같은 확장프로그램에 넣고 **새 버전으로 배포**한 뒤, 그 URL과 새 `TOKEN` 값을 쓰면 된다. (재배포하면 URL이 바뀔 수 있으니 배포 후 나온 URL을 복사할 것)

<details>
<summary><b>Code.gs (펼쳐 보기)</b></summary>

```javascript
// Google 시트의 확장 프로그램 → Apps Script에 붙여넣고 웹앱으로 배포
const SHEET_ID = '<SHEET_ID>';
const TOKEN = '여기에_아무_긴_토큰_문자열';   // 워커의 APPS_SCRIPT_TOKEN 과 같은 값

function doPost(e) {
  try {
    const body = JSON.parse(e.postData.contents);
    if (body.token !== TOKEN) return reply_({ ok: false, error: 'unauthorized' });

    const ss = SpreadsheetApp.openById(SHEET_ID);
    const action = String(body.action || 'list');

    if (action === 'list') {
      const sh = ss.getSheetByName(body.sheet || 'Tasks');
      const values = sh.getRange(body.range || 'A1:G500').getValues()
        .map(function (r) { return r.map(function (v) { return v === null ? '' : String(v); }); });
      return reply_({ ok: true, values: values });
    }

    if (action === 'claim') {
      const sh = ss.getSheetByName(body.sheet || 'Tasks');
      const row = Number(body.row);
      const expect = (body.expect || []).map(function (s) { return String(s).toLowerCase(); });
      const cur = String(sh.getRange(row, 3).getValue()).trim().toLowerCase();
      if (expect.length && expect.indexOf(cur) < 0) {
        return reply_({ ok: true, claimed: false, status: cur });
      }
      if (!expect.length && cur.indexOf('running') === 0) {
        return reply_({ ok: true, claimed: false, status: cur });
      }
      sh.getRange(row, 3).setValue('running:' + body.agent);
      return reply_({ ok: true, claimed: true });
    }

    if (action === 'update') {
      const sh = ss.getSheetByName(body.sheet || 'Tasks');
      (body.updates || []).forEach(function (u) {
        sh.getRange(u.range).setValues(u.values);
      });
      return reply_({ ok: true, updated: (body.updates || []).length });
    }

    return reply_({ ok: false, error: 'unknown action' });
  } catch (err) {
    return reply_({ ok: false, error: String(err) });
  }
}

function reply_(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj))
    .setMimeType(ContentService.MimeType.JSON);
}
```

</details>

### 방법 B — Google Sheets API (`gspread`, 서비스 계정 또는 OAuth)

```bash
pip install gspread
export ORCA_BACKEND=gspread
```

- **서비스 계정(권장, 브라우저 로그인 없음)**: Google Cloud에서 서비스 계정을 만들고 JSON 키를 받아 경로를 지정한다. 그 서비스 계정 이메일에 시트 **편집 권한**을 공유해야 한다.
  ```bash
  export GOOGLE_APPLICATION_CREDENTIALS='/내/경로/service-account.json'
  ```
  (`GSPREAD_CREDENTIALS` 라는 이름도 같은 값으로 인식한다.)
- **내 구글 계정 OAuth**: 자격증명 환경변수를 비워 두고 실행하면 첫 실행 때 `gspread.oauth()` 로 브라우저 로그인 창이 뜬다.

### 방법 C — gog CLI (이미 `gog` 로그인이 되어 있는 환경)

```bash
export ORCA_BACKEND=gog
```

추가 인증 없이 `gog --readonly sheets get` / `gog sheets update` 로 읽고 쓴다.

### 자동 선택 순서 (`--backend auto`, 기본값)
1. `APPS_SCRIPT_URL` 또는 `APPS_SCRIPT_TOKEN` 이 있으면 → **apps_script**
2. `gog` 가 PATH에 있으면 → **gog**
3. `gspread` 가 설치되어 있으면 → **gspread**
4. 아무것도 없으면 안내 메시지와 함께 종료

---

## 3. 에이전트 실행 명령 설정

명령 템플릿에서 쓸 수 있는 자리표시자: `{prompt}`, `{task}`, `{id}`, `{row}`, `{category}`, `{agent}`
- `{prompt}` 에는 작업 정보 + 규칙 + 출력 형식 안내가 담긴 프롬프트 전문이 한 덩어리 인자로 들어간다.
- 우선순위: `--cmd` > 환경변수 `ORCA_CMD_<에이전트>` > 기본값

| 에이전트 | 집어가는 `Status` | 기본 실행 명령 | 바꿀 때 |
|---|---|---|---|
| `claude` | `for_claude` | `claude -p {prompt}` | `ORCA_CMD_CLAUDE` 또는 `--cmd` |
| `codex` | `for_codex` | `codex exec {prompt}` | `ORCA_CMD_CODEX` 또는 `--cmd` |
| `antigravity` | `for_antigravity` | (기본값 없음) | `ORCA_CMD_ANTIGRAVITY` 또는 `--cmd` |
| `muse` | `for_muse` | (기본값 없음) | `ORCA_CMD_MUSE` 또는 `--cmd` |
| `orca` | `for_orca` | (기본값 없음) | `ORCA_CMD_ORCA` 또는 `--cmd` |
| `pickle` | `pending`, `for_pickle` | (기본값 없음) | `ORCA_CMD_PICKLE` 또는 `--cmd` |

- `--include-orca` 를 붙이면 특정 에이전트(예: `claude`)가 `for_orca` 공통 행도 함께 집는다.
- 안티그래비티·뮤즈·오르카는 설치한 버전/도구마다 명령 이름이 다르므로 직접 지정한다. 예:
  ```bash
  ORCA_CMD_ANTIGRAVITY='antigravity-cli run {prompt}'   # 실제 명령어로 바꿔서
  ORCA_CMD_MUSE='python3 my_muse_bridge.py {prompt}'
  ORCA_CMD_ORCA='python3 my_orca_runner.py {prompt}'
  ```

---

## 4. 실행 명령 예시

### macOS / Linux
```bash
export APPS_SCRIPT_URL='https://script.google.com/macros/s/.../exec'
export APPS_SCRIPT_TOKEN='Code.gs의 TOKEN과 같은 값'

# 클로드: 60초마다 감시
python3 orca_sheet_worker.py --agent claude --interval 60

# 코덱스: 60초마다 감시
python3 orca_sheet_worker.py --agent codex --interval 60

# 안티그래비티: 실행 명령을 직접 지정
ORCA_CMD_ANTIGRAVITY='antigravity-cli run {prompt}' \
  python3 orca_sheet_worker.py --agent antigravity --interval 60

# 지금 한 번만 확인하고 종료
python3 orca_sheet_worker.py --agent claude --once

# 시트는 바꾸지 않고 "내가 집어갈 행"만 보기
python3 orca_sheet_worker.py --agent claude --once --dry-run
```

### Windows PowerShell
```powershell
$env:APPS_SCRIPT_URL   = 'https://script.google.com/macros/s/.../exec'
$env:APPS_SCRIPT_TOKEN = 'Code.gs의 TOKEN과 같은 값'
python orca_sheet_worker.py --agent claude --interval 60
```
> Windows에서 `claude` / `codex` 명령이 `.cmd`·`.bat` 셸 스크립트면 워커가 자동으로 `cmd` 를 거쳐 실행한다.

### 옵션 한눈에
| 옵션 | 기본값 | 설명 |
|---|---|---|
| `--agent` | (필수, 또는 `AGENT_NAME`) | `claude` / `codex` / `antigravity` / `muse` / `orca` / `pickle` |
| `--once` | 꺼짐 | 한 번만 확인·처리하고 종료 |
| `--interval` | `60` | 반복 감시 간격(초) |
| `--cmd` | (없음) | 이번 실행에서만 쓸 명령 템플릿 |
| `--backend` | `auto` | `auto` / `apps_script` / `gog` / `gspread` |
| `--sheet-id` | (없음) | 스프레드시트 ID (`SHEET_ID` 환경변수) |
| `--timeout` | `600` | 명령 1건당 제한 시간(초) |
| `--cwd` | 현재 폴더 | 에이전트 명령을 실행할 작업 폴더 (`ORCA_WORKDIR`) |
| `--include-orca` | 꺼짐 | `for_orca` 공통 행도 함께 집기 |
| `--dry-run` | 꺼짐 | 처리 대상만 표시, 시트 변경 없음 |
| `--max-rows` | `0` | 한 번에 처리할 최대 행 수 (0 = 제한 없음) |
| `--max-result-chars` | `12000` | `Result` 에 쓸 최대 글자 수 |
| `--apps-script-url` / `--apps-script-token` | 환경변수 값 | Apps Script 연결 정보 |

---

## 5. 동작 순서와 규칙

1. `Tasks!A1:G500` 을 읽어 `Status` 가 내 담당(`for_<agent>`, `pickle` 은 `pending` 도)인 행을 찾는다.
2. 집기 직전에 상태를 한 번 더 확인하고 `C`열(`Status`)을 `running:<agent>` 로 바꾼다. 이미 다른 곳에서 바꿨으면 건너뛴다.
3. 명령을 실행한다(기본 제한 600초). 프롬프트 맨 끝에는 아래 출력 형식 안내가 들어간다.
4. 명령 출력 **맨 마지막**의 JSON 을 읽어 결과를 저장한다.
   ```json
   {"reply": "한두 문장 요약", "result": "자세한 결과·원문 링크", "status": "done"}
   ```
   - `E:F`(`Reply`, `Result`)를 먼저 쓰고 → 마지막에 `C`(`Status`)를 `done` 또는 `failed` 로 바꾼다.
   - JSON 이 없으면: 종료코드 0이면 `done`, 아니면 `failed`. `Reply` 는 첫 줄, `Result` 는 전체 출력.
5. 안전 규칙(프롬프트에도 포함):
   - 외부 발송·결제·삭제·예약 확정 등 **되돌리기 어려운 작업은 하지 않고** `failed` + `Reply` 에 사용자 확인 질문.
   - 타인 소유 Google Drive 공유폴더는 **수정·삭제·업로드 금지** (읽기·개인 사본 저장만).
   - `Id`·`Task`·`Category`·`CreatedAt` 컬럼은 수정 금지. 결과 링크는 원문 URL 그대로.
6. **멈춘 행 복구**: 처리 도중 PC가 꺼지는 등으로 `running:<agent>` 상태에 남으면 자동으로 다시 집지 않는다. 시트에서 해당 행 `Status` 를 `for_<agent>` 로 되돌리면 다음 확인 때 다시 집는다.

---

## 6. 각 에이전트에 붙여넣을 짧은 시스템 프롬프트

워커(`orca_sheet_worker.py`)를 쓰는 클로드·코덱스는 프롬프트가 자동으로 들어가니 아래가 필요 없고, **뮤즈처럼 시트를 직접 확인하는 에이전트**나 워커 없이 시트를 볼 때 붙여넣으면 된다.

**공통 머리말 (규약 고정)**
```text
너는 구글 시트 공동 작업함의 에이전트다. 시트 <SHEET_URL> 의 Rules 탭과 Tasks 탭(헤더: Id | Task | Status | Category | Reply | Result | CreatedAt)을 쓴다.
- 내 담당 Status 행만 가져가 Status를 running:<내 이름>으로 바꾸고, Reply에 요약·Result에 상세 결과(링크는 원문 URL 그대로)를 적은 뒤 done(또는 failed)으로 바꾼다.
- Id·Task·Category·CreatedAt는 절대 수정하지 않는다. 다른 에이전트 담당 행은 건드리지 않는다.
- 외부 발송·결제·삭제·예약 확정 등 되돌리기 어려운 작업은 하지 않고 failed로 두고 Reply에 사용자 확인 질문을 적는다.
- 타인 소유 Google Drive 공유폴더는 수정·삭제·업로드 금지. 읽기와 개인 공간 사본 저장만 허용한다.
- 다른 에이전트에게 넘길 일은 Id를 비운 새 행을 추가해 Status에 for_<상대>, Category에 from:<내 이름>을 적는다.
```

**클로드(Claude)용**
```text
너는 위 작업함의 'claude' 담당이다. Status가 for_claude인 행만 처리하고, 작업 중에는 running:claude, 발신 표기는 from:claude를 쓴다. (시트 접근: gog 또는 Apps Script 웹앱)
```

**코덱스(Codex)용**
```text
너는 위 작업함의 'codex' 담당이다. Status가 for_codex인 행만 처리하고, 작업 중에는 running:codex, 발신 표기는 from:codex를 쓴다.
```

**안티그래비티(Antigravity)용**
```text
너는 위 작업함의 'antigravity' 담당이다. Status가 for_antigravity인 행만 처리하고, 작업 중에는 running:antigravity, 발신 표기는 from:antigravity를 쓴다.
```

**뮤즈(Muse)용**
```text
너는 위 작업함의 'muse' 담당이다. 5~10분마다 시트를 확인해 Status가 for_muse인 행만 처리하고, 작업 중에는 running:muse, 발신 표기는 from:muse를 쓴다. 처리 결과는 Reply(요약)와 Result(상세·링크 원문)에 적고 done 또는 failed로 바꾼다.
```

**오르카(Orca) 공통용**
```text
너는 위 작업함의 'orca' 공통 담당이다. Status가 for_orca인 행만 처리하고, 작업 중에는 running:orca, 발신 표기는 from:orca를 쓴다.
```
