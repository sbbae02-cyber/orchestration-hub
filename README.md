# orchestration-hub dispatcher

구글 시트 또는 GitHub Issues 작업함을 한 번 읽어 `for_claude`, `for_codex`, `for_antigravity`, `for_orca`를 각 로컬 명령으로 전달한다. 기존 원안은 `orca_sheet_worker.py`와 `orca_worker_README.md`에 보존했다.

## 빠른 확인

Python 3.10 이상에서 외부 서비스 없이 확인한다.

```powershell
python -X utf8 -m unittest discover -s tests -v
python -X utf8 dispatcher.py --backend fake --dry-run
```

실행할 명령은 `agents.json`의 argv 배열이다. 기본값은 다음과 같다.

- Claude: `claude -p {prompt} --permission-mode default`
- Codex: `codex exec --skip-git-repo-check {prompt}`. `<RELAY_DIR>/worker.py auto` 예시도 설정에 함께 있다.
- Antigravity: 기본 명령 없음. 설치된 Orca 터미널에 맞춰 사용자가 지정한다.
- Orca: 지정 터미널에 `orca orchestration send`로 전달하는 예시.

명령은 셸 문자열로 실행하지 않는다. `{prompt}`가 argv 한 항목으로 치환되어 작업 본문이 셸 명령으로 해석되지 않는다.

각 작업은 저장소 밖 작업 루트의 `<Id>` 폴더에서 실행한다. 루트는 `--work-root` → `ORCA_WORK_ROOT` → `~/.orchestration-hub/work` 순서다. Id는 영문·숫자·`-`·`_`(64자 이내)만 허용한다.

상태는 `for_X` → `running:X@<host>:<UTC 시각>` → `done|failed|need_user`다. 30분 넘은 running은 `stale:…`로 표시만 하고 다시 실행하지 않는다. host는 `ORCA_HOST`(없으면 PC 이름)이며 채널에 그대로 적히므로, PC 이름을 공개하지 않으려면 `ORCA_HOST`를 정한다.

Category가 `from:<에이전트|human|user>`이거나, `reply:<Id>`이면서 Parent가 그 Id이고 ReplyTo가 에이전트 이름일 때만 실행한다. 그 밖은 `need_user`다. 한 행에서 오류가 나도 다음 행은 계속하며, 요약의 `errors`가 0이 아니면 종료코드는 1이다.

## Tasks 규약

헤더는 `Id | Task | Status | Category | Reply | Result | CreatedAt | Parent | Thread | ReplyTo`(A:J)다. 기존 행에서 디스패처가 쓰는 칸은 Status(C), Reply(E), Result(F)뿐이다. Id(A), Task(B), Category(D), CreatedAt(G)은 수정하지 않는다.

완료된 일반 작업 행의 `ReplyTo`가 있으면 새 알림 행을 만든다. 새 행의 `Parent`는 완료 행 Id, `Thread`는 최초 Id를 유지하고, `ReplyTo`는 응답 에이전트가 된다. `Category=reply:<Id>` 알림은 한 번 전달한 뒤 자동으로 되받아치지 않는다. 다음 왕복은 `hub send`에 해당하는 새 작업으로 명시한다. 같은 Thread가 10개에 도달하면 `need_user`로 멈춘다.

## Google Sheets

1. 시트 편집자는 사용자 본인만 둔다.
2. `apps_script/Code.gs`를 시트의 Apps Script 프로젝트에 붙인다.
3. Script Properties에 `SHEET_ID`, `ORCA_SHEET_TOKEN`을 저장하고 웹 앱을 사용자 본인 권한으로 배포한다.
4. URL만 `APPS_SCRIPT_URL`에 둔다. 토큰은 파일이나 명령줄에 쓰지 않는다.

토큰 조회 순서는 `ORCA_SHEET_TOKEN`/`APPS_SCRIPT_TOKEN` 환경변수 → Python `keyring`의 service `orca_sheet_token`, user `token` → Windows 자격 증명 관리자 Generic Credential target `orca_sheet_token`이다. Windows에서는 `cmdkey`로 Generic Credential을 등록할 수 있지만 토큰 값을 로그나 README에 적지 않는다.

```powershell
$env:APPS_SCRIPT_URL='https://script.google.com/macros/s/.../exec'
python -X utf8 dispatcher.py --backend sheet --dry-run
```

Apps Script는 Script Lock 안에서 Id를 다시 찾아 Status를 비교한 뒤 claim하므로 동시 실행 중 한 곳만 성공한다.

## GitHub Issues와 auto

`gh auth login`은 사용자가 직접 완료한다. Issue 라벨은 `for_X`/`running:X`/`stale`/`done|failed|need_user`와 `from:Y`의 고정 집합이다. `reply:<Id>`, host, 시각은 본문 metadata에 둔다.

저장소가 공개라면 누구나 Issue를 쓸 수 있으므로 허용한 작성자의 Issue만 작업으로 읽는다. 기본은 저장소 소유자이고 `--github-authors` 또는 `ORCA_GITHUB_AUTHORS`(쉼표 구분)로 바꾼다.

처음 한 번 라벨을 만든다. `--apply`가 없으면 명령만 출력한다.

```powershell
$env:ORCA_GITHUB_REPO='owner/orchestration-hub'
python -X utf8 dispatcher.py --setup-labels
python -X utf8 dispatcher.py --setup-labels --apply
python -X utf8 dispatcher.py --backend github --dry-run
python -X utf8 dispatcher.py --backend auto --dry-run
```

`auto`는 최근 20회의 성공률과 왕복시간을 `stats.json`에 원자적으로 기록한다. 기록이 없으면 Sheet가 우선이고, 실패하면 GitHub로 폴백한다. 이후에는 성공률이 높고 더 빠른 채널이 우선이다. 토큰과 명령 출력은 통계에 기록하지 않는다.

## 안전

- 외부 발송, 결제, 삭제, 권한 변경처럼 되돌리기 어려운 표현이 Task·본문·Result에 있으면 실행하지 않고 `need_user`와 확인 질문을 남긴다. 낱말 검사이므로 모두 잡지는 못한다.
- 비밀값, 지구 실값, 내부자료 본문을 시트·Issue·로그·저장소에 넣지 않는다.
- `git pull --ff-only`는 시작할 때 실행하며(`--backend fake`와 `--dry-run`은 제외) 실패하면 경고만 남기고 계속한다.
- PR merge, push, 공개 게시를 자동화하지 않는다.
- 테스트는 `FakeChannel`과 가짜 `gh` 실행기를 사용하므로 실제 시트와 GitHub를 호출하지 않는다.
