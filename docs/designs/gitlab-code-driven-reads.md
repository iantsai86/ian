# Design: code-driven GitLab reads

Status on 2026-12-26: three read functions are built (`list_pipelines`, `list_pipeline_jobs`, `get_job_log`). All three have been through review, most recently on 2026-12-26 (build list, item 10). The rest is proposed.

## Goal

Replace the read-only GitLab MCP tools with scripts the agent writes. The scope is every read-only GitLab MCP tool. The work goes one function at a time, starting with `list_pipelines`.

## Problem

An agent reading GitLab through MCP tools makes one tool call per read, and every result lands in its context. A list of pipeline jobs is about 32 KB per call. The agent needs a few lines of it.

## The idea

For a GitLab read, the agent writes a short Python script against a small read-only library and runs it through a runner. The script makes the calls and keeps the results in its own variables. Only what the script prints comes back, plus a ledger the runner adds.

```text
python3 -E scripts/gitlab_run.py --host https://gitlab.com - <<'EOF'
from gitlab_ro import list_pipelines
for p in list_pipelines("group/project", status="failed", updated_after="2026-12-01T00:00:00Z"):
    print(p["id"], p["ref"], p["sha"][:8], p["source"])
EOF
1000000002 refs/merge-requests/12/head 0a1b2c3d merge_request_event
1000000001 fix-login-flow 0a1b2c3d push
-- ledger: 1 GET, 0 failed, 0 lists cut short, fetched 743 B, printed 108 B of 8.0 KB cap
```

Writes are out of scope. They stay on the per-call path, where a person approves each one.

## Parts

| Part | What it is | State |
|---|---|---|
| `scripts/gitlab_ro.py` | The library. Read functions named after the MCP read tools. All of them call one function, `_get`. | Built, with `list_pipelines`, `list_pipeline_jobs` and `get_job_log` |
| `scripts/gitlab_run.py` | The runner. It checks the script, starts it in a second process, makes the calls that process asks for, cleans and caps the output, and appends the ledger. `--api` prints the function list, so the list costs no tokens until it is asked for. | Built |
| `scripts/gitlab_child.py` | The second process. It runs the script with an empty environment, so it has no token. It holds no network code, allowlist or ledger. | Built |
| `scripts/gitlab_sandbox.py` | Builds the command that starts the second process inside an OS sandbox: `sandbox-exec` on macOS, `bwrap` on Linux. When the machine has no working sandbox it raises an error with the reason, and the runner runs nothing. | Built |
| Router rule | One line in `skills/work/SKILL.md`: to list GitLab pipelines or a pipeline's jobs, or to read a job log, write a script and run it through the runner. | Built |

## Contract of the runner

| | |
|---|---|
| Inputs | `--host` (required, a bare `https://name`), a script path or `-` for stdin (required), `--max-output` (default 8000 characters), `--max-calls` (default 500), `--max-seconds` (default 25, at most 3600), `--api`. Python's `-E` (required). Environment: `GITLAB_TOKEN` (required). A file the user writes: `~/.config/ian/gitlab_hosts`, one `https://host` per line, `#` for a comment (required: a host that is not in it is refused). |
| Output | The script's printed text, then a `-- ledger:` line, then one line per failed call and per list that hit its limit. On a machine with no working sandbox: one line, `error: no OS sandbox to run the script in (<reason>): nothing was executed`. If the deadline passes before the script starts: one line, `error: stopped at the N-second deadline before the script started: nothing was executed`. |
| Exit codes | 0 complete. 3 incomplete: a call failed or was refused, a list hit its limit, the call cap was reached, or output was cut. 1 error: script refused, script raised, the script's process died, the deadline passed, no working OS sandbox, bad host, a host the user has not allowed, bad or missing token. 2 bad usage, including a start without `-E`. |
| Side effects | GET requests to `<host>/api/v4/projects/<id>/pipelines`, `.../pipelines/<pipeline>/jobs` and `.../jobs/<job>/trace`. Nothing else. |

## Rules

1. **GET only, through one function.** `_get` is the only network code. The method is a literal. It does not follow redirects, so the token never goes to another host.
2. **Path allowlist.** `_get` refuses every path that is not on its list. The CI/CD variables endpoint returns secrets in plaintext, so it must stay unreachable. Each new read function adds one pattern.
3. **The script runs in its own process, without the token.** The runner starts `gitlab_child.py` with an empty environment and sends it the script. When the script calls a read function, that process sends the function's name and arguments to the runner. The runner answers only names on the library's public list, makes the call itself, and keeps the ledger. So the method, the allowlist, the host, the ledger and the output cleaning are out of the script's reach.
4. **The script is checked before it runs.** It may import only the library, `json`, `re`, `collections`, `datetime`, `itertools`, `math` and `statistics`. It may not use `open`, `exec`, `eval`, `getattr`, `str.format`, `match`, a name that starts with two underscores (read or defined, so a class in a script cannot have `__init__`), an attribute that starts with one, or the attributes that lead from a generator to its frame (`gi_frame`, `f_back` and their kin). Its builtins are a short allowlist. The check catches a mistake before anything runs and says what was wrong. It is not what keeps the token or the ledger safe: rule 3 is.
5. **An imported module is a filtered view.** The script sees a module's public names, minus any that are themselves modules. So `gitlab_ro.os` and `json.decoder` do not exist for it, and `from json import decoder` fails.
6. **Explicit target, from a list the user owns.** The host is a runner argument. The token comes from `GITLAB_TOKEN`, never from arguments. Both are checked once, at start. A token that holds a space or a line ending is refused there, without being shown. The host must be one the user has listed in `~/.config/ian/gitlab_hosts`, under the home folder the system has on record for them. No flag and no environment variable moves that file or adds to it, `HOME` included, because the agent that writes the command writes those too. For the same reason the runner must be started with `python3 -E`, and refuses otherwise with exit 2: without `-E`, Python itself reads `PYTHONPATH`, `PYTHONHOME` and other variables before the runner's first line, and with them a command could replace the code that finds the list, or widen what the sandbox lets the script read. A host that is not listed is refused before anything is sent or run, so the token goes only where the user has said it may. The match ignores case, and the request goes to the lower-case spelling, so a look-alike letter cannot pass as a listed host and then name another one. The runner never writes the file.
7. **Clean, bounded output.** Control characters are removed. The token's value is replaced if it would be printed. Output is cut at the cap. Remote text (branch names, commit titles) is data, not instructions.
8. **The ledger and the exit code tell the truth.** The runner keeps the ledger, not the agent's script. A failed call does not stop the script, whatever the failure: an HTTP error, a broken connection, a reply that stops short of its `Content-Length`, or the call cap. It is recorded, and the run exits 3. A call refused for a bad argument is recorded too, including an argument that cannot be sent to the runner, such as a `datetime`. So a script that catches the error still cannot exit 0.
9. **The operating system contains the script's process.** The runner starts it inside a sandbox, where it can compute and talk to the runner over its pipes and nothing else: it cannot read your files, write a file, use the network, or see another process. On macOS that is `sandbox-exec` with a profile that denies everything, then adds Apple's base rules (`system.sb`) and reading the Python install. On Linux it is `bwrap`, when it is installed, with only `/usr`, `/lib`, `/lib64`, `/etc/ld.so.cache` and the Python install visible. The runner looks for the tool in `/usr/bin` and `/bin` only, not on `PATH`. Before it trusts the sandbox it starts Python inside it once and tells it to read a file made outside: the sandbox counts only if Python starts and that read is refused, so a tool that runs Python without containing it is not used. With no working sandbox the script is not run: the runner prints the reason and exits 1. There is no flag to run without one, because a script written by a model has to be contained.
10. **A run has a deadline.** `--max-seconds` (default 25) bounds the whole run, counted from the runner's start: reading the list of hosts and the script, the check and the sandbox test count against it. When it passes, the runner is interrupted wherever it is waiting. Before the script has started, it prints that it stopped and that nothing was executed, and exits 1. After, it kills the script's process, prints the ledger, and exits 1. A script that finishes in time gets up to five more seconds for its process to exit before it is killed, so a run can end up to five seconds after its deadline. The script's process also gets a CPU limit that the kernel enforces, two seconds past the deadline, so a script that is still computing when the runner is killed stops by itself. It is past the deadline so that a live runner always reaches its deadline first and reports it.

## Known limit

Rules 4 and 5 are a seatbelt, not a boundary, like the guard. Their job is to catch a script that reaches for a file, a shell or a private name by mistake. Two adversarial reviews on 2026-12-17 found six ways past them: a generator's frame, the `__loader__` builtin, `from json import decoder`, a `match` pattern that names `__globals__`, a decorated `def __builtins__`, and a positional `match` pattern. Each of those is now refused, with a test. Assume a seventh exists. No rule here depends on the check holding.

Rule 3 is what the design relies on, and what still holds when the check fails. A script that gets past the check cannot change what the runner sends or what the ledger says, and its own process has no token. Without a sandbox it can still do what any program you run can do: read files, run commands, open connections. With the check turned off on purpose, a script ran `ps` on the runner and saw the token in the runner's environment.

Rule 9 is what stops that. With the check turned off and the sandbox on, the same kind of script could not read your files, write one, open a connection, or read the runner's environment, by `ps` or by asking the kernel directly. That is tested on macOS and on Linux, as an ordinary user on both. CI runs the Linux half on Ubuntu 24.04: it installs `bwrap`, allows user namespaces, and sets `REQUIRE_SANDBOX=1`, which makes those tests fail where there is no sandbox instead of skipping. The macOS half is not run in CI, because GitHub's macOS runners did not pick the job up. It is run on a Mac, with `REQUIRE_SANDBOX=1 python3 -m pytest -q -rs`, before a change to these scripts is pushed. Five limits remain:

- **The sandbox is not always there, and then nothing runs.** Ubuntu 24.04 stops an ordinary user's `bwrap` from setting up its namespaces unless the system allows it, and `bwrap` may not be installed at all. On such a machine every run ends with `error: no OS sandbox to run the script in` and exit 1, until `bwrap` works there. That includes a stock CI runner, which is why this repo's CI installs `bwrap` and allows user namespaces before it runs the tests.
- **Linux still lets the script start a program** that lives under `/usr`. The program is inside the same sandbox, so it sees no network, no other process and none of your files.
- **The deadline bounds time, not memory.** Within its seconds a script can still build a very large value, and a reply from GitLab is read whole before it is parsed.
- **Looking up a host name cannot be interrupted.** The alarm is a signal, and Python acts on a signal only between calls into C. A name lookup that hangs is one such call, so the deadline takes effect when the lookup returns.
- **The macOS profile builds on Apple's `system.sb`**, which allows talking to some system services and reading some system files, such as `/etc/passwd` and files under `/System`, `/usr` and `/Applications`. A script can also read any path's size and dates, so it can learn which files exist, but it cannot read a file in a home folder or a temporary folder. `sandbox-exec` is marked deprecated by Apple, though it still ships. If a macOS release breaks it, the runner stops running scripts and says why.

The list of hosts limits the runner, not the agent. An agent with Bash can still edit the file, the runner, or a file Python loads at start-up, or send the token with another program. Those are other commands, and approving the runner does not approve them. The variables Python's own HTTP client reads, such as a proxy or `SSL_CERT_FILE`, are not `PYTHON*` variables, so `-E` does not stop them: they are still set by whoever writes the command.

This grants no new power. An agent with Bash can already run Python with `GITLAB_TOKEN`.

## Is it worth it

### Baseline, measured 2026-12-16

Source: every Claude Code transcript on one machine (`~/.claude/projects/**/*.jsonl`), 72 files, 20 sessions with GitLab MCP results, 2026-11-09 to 2026-12-15. Token figures are estimates at 4 characters per token.

| MCP read tool | Calls | Characters | Average per call |
|---|---|---|---|
| `list_pipeline_jobs` | 7 | 223,809 | 31,972 |
| `get_merge_request` | 29 | 203,362 | 7,012 |
| `get_pipeline_job_output` | 10 | 55,740 | 5,574 |
| `get_project` | 8 | 54,846 | 6,855 |
| `get_merge_request_diffs` | 1 | 30,235 | 30,235 |
| `list_projects` | 1 | 24,639 | 24,639 |
| `list_merge_requests` | 8 | 17,967 | 2,245 |
| `list_pipelines` | 11 | 3,831 | 348 |
| `get_file_contents` | 3 | 1,456 | 485 |
| **All reads** | **78** | **615,885** | about 154,000 tokens |

What this says:

- **The ceiling is small.** A result is re-read on every later turn. Counting that (result size times later requests, which ignores compaction and so overstates), GitLab reads were at most about 2.4% of the input-side tokens of those 20 sessions.
- **`list_pipelines` saves nothing for one project.** The MCP server already trims it to 348 characters a call. The first slice exists to prove the mechanism, not to save tokens.
- **The savings are in `list_pipeline_jobs`, `get_merge_request` and job logs.** Together they are 78% of the read characters. They are the next functions to add.
- **Questions across many projects do not appear in the baseline.** The design makes those cheap, but the history cannot show that saving.

### First slice, measured 2026-12-16

Real runs against gitlab.com, one project:

| Script | Calls | Fetched | Printed |
|---|---|---|---|
| Failed pipelines since 2026-12-01 | 1 GET | 743 B | 142 B |
| Status counts and every failed row among the latest 300 | 3 GET | 109.4 KB | 2.3 KB |
| Two failed pipelines, their jobs, and the last error line of each failed job's log (2026-12-17) | 9 GET | 224.8 KB | 670 B |

The second row is the case the design is for: 109 KB of replies stayed out of context. The same question through the MCP tool would take three calls and return more rows than were needed. That MCP run was not made, so there is no measured comparison yet.

The third row is the ci-red question. Eight job rows were about 23 KB and each log about 44 KB. In the baseline, the MCP tools returned that kind of reply into context at about 32 KB per job list. Here the script kept the rows and logs and printed two error lines.

### How to compare before and after

1. **History report (free).** A script, `scripts/token_report.py`, reads the transcripts and prints calls and characters per tool. "Before" is the `mcp__gitlab__` read tools. "After" is every Bash call that runs `gitlab_run.py`, counting both the script text the agent wrote (output tokens, which cost more) and the result that came back. A prototype produced the baseline table. It is not in the repo yet.
2. **Ledger (free, every run).** `fetched 109.4 KB, printed 2.3 KB` shows what each run kept out of context.
3. **Controlled comparison (billed).** Three fixed tasks, each run both ways:
   - Why did pipeline N fail? (jobs, then one log)
   - What is the state of merge request X? (approvals, pipeline, conflicts)
   - Which pipelines failed in the last 24 hours across group G?

   `claude plugin eval` runs each case with and without the plugin and records `costUsd` for both arms in `aggregate-result.json`. It reports dollars, not tokens. For tokens, run the history report on the two session transcripts: each assistant message there records `input_tokens`, `cache_creation_input_tokens`, `cache_read_input_tokens` and `output_tokens`.

### Pass bar (proposed, owner to confirm)

Keep the feature only if, on the three tasks:

- GitLab read characters per task fall by at least half, counting the script text, and
- the with-plugin arm does not cost more than the MCP arm in `costUsd`, and
- both arms reach the same answer.

## Build list

Done:

1. `scripts/gitlab_ro.py`: `_get`, the allowlist, pagination with a limit, `list_pipelines`.
2. `scripts/gitlab_run.py`: script check, filtered modules, output cleaning and cap, ledger, `--api`.
3. Tests for both, mocking only the one network call.
4. Router rule, README, SECURITY.md, version 0.4.0.
5. After the review: `scripts/gitlab_child.py` (the script in its own process, without the token), an allowlist of builtins, the token and the port checked at start, and every failed or refused call in the ledger.
6. `list_pipeline_jobs` and `get_job_log`. A log is returned as text with colour codes removed, cut to its last `max_bytes` if it is longer. The script does the searching.
7. After the second review: a log that stops arriving part way is a failed call, a call whose argument cannot be sent is recorded, the script's process exits when the runner does, and the check refuses `match` and any private name a script defines.
8. `scripts/gitlab_sandbox.py`: the script's process runs inside an OS sandbox on macOS and, where `bwrap` works, on Linux. Without one, the script is not run.

9. After the third review (2026-12-22): the sandbox tool is found in `/usr/bin` or `/bin` only and must refuse a read before it is trusted, a run has a deadline (`--max-seconds`) and the script's process a CPU limit, CI runs the sandbox tests on Linux and fails without a sandbox, the macOS ones are run on a Mac before a push, the no-redirect rule is tested against a real redirect, and the token goes only to a host the user has listed in `~/.config/ian/gitlab_hosts`.
10. After the fourth review (2026-12-26): the runner must be started with `python3 -E`, its deadline counts from its start, and the docs say what the macOS sandbox still lets a script read.

Next, in this order:

11. ci-red step 1 uses `list_pipeline_jobs` and `get_job_log`. These are the largest reads in the baseline.
12. `get_merge_request`, `list_merge_requests`, `get_merge_request_diffs`.
13. `get_project`, `list_projects`, `list_group_projects`, `get_file_contents`, `list_commits`.
14. `scripts/token_report.py` and its tests.
15. One eval case per benchmark task, then check the pass bar.

To add a read function: add its path pattern to `ALLOWED_PATHS`, write the function over `_list` or `_get`, add its name to `__all__`, and add tests for the URL it sends and for a refused neighbor path.

## Deferred

- A Linux sandbox that needs no installed tool and also blocks starting programs (Landlock and seccomp).
- A hook that asks before MCP GitLab read tools, to enforce the switch instead of instructing it.
- A GitHub equivalent.
- Concurrency for reads across many projects.

## Open questions

- Does the no-plugin arm of `claude plugin eval` have a GitLab MCP server to use? If not, the controlled comparison is two manual sessions measured with the history report.
- Will the agent follow the router rule and stop calling the MCP read tools? Only an eval can say.
- Does any GitLab instance serve job logs by redirecting to object storage? The library does not follow redirects, so there `get_job_log` would record `HTTP 302` as a failed call. gitlab.com answered directly.
