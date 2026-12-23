# Hub rules

- Tasks use `Id | Task | Status | Category | Reply | Result | CreatedAt | Parent | Thread | ReplyTo`.
- A local dispatcher may change only Status, Reply, and Result on an existing task.
- Id, Task, Category, and CreatedAt are immutable. Never claim another agent's `for_X` task.
- Status flow: `for_X` → `running:X@<host>:<UTC time>` → `done` | `failed` | `need_user`.
- A task running for more than 30 minutes is marked `stale:X@<host>:<time>`. It is never re-run automatically.
- A task runs only when Category is `from:<known agent|human|user>`, or `reply:<Id>` with Parent equal to that Id and ReplyTo a known agent. Anything else becomes `need_user`.
- Replies create a new `for_<ReplyTo>` task with Parent set to the answered Id and Thread retained.
- Stop a thread at 10 hops and ask the user.
- Never put credentials, district data, or internal document bodies in Sheet, Issues, logs, or this repository.
- Irreversible work becomes `need_user` with a confirmation question. PR merging remains user-only.
- GitHub Issues: only issues written by an allowed author (default: the repository owner) are tasks. Status and sender use the fixed label set; `reply:<Id>`, host and time stay in the body metadata (`<!-- hub-meta {...} -->`).
