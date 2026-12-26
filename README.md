# ian

A Claude Code plugin for CI/CD automation engineering: Python scripts, CI YAML configuration, and infrastructure as code (OpenTofu). Built for Claude Code in VS Code.

Automation code runs unattended with real credentials, so a mistake doesn't crash in front of anyone: it ships, reruns on every pipeline, and touches shared infrastructure. ian makes the agent back every claim with evidence, and its guard asks you before the agent runs a shell command it recognizes as changing shared state, such as `tofu apply`, `git push`, or a merge. The guard reads shell commands only; MCP tool calls, CLIs it has no rule for (`kubectl`, `helm`, `databricks`), and what a script does internally go unchecked.

**Status:** maintained for my own use. Issues are welcome and may get fixed, but there's no promise of support, fixes, or a timeline.

## Install

From GitHub:

```bash
claude plugin marketplace add iantsai86/ian
claude plugin install ian@ian
```

For one session from a local checkout, without installing:

```bash
claude --plugin-dir path/to/ian
```

Run `/reload-plugins` after editing. Don't also register the local checkout as a marketplace: two marketplaces can't share the name `ian`.

The plugin adds about 400 tokens to every session (`claude plugin details ian`). The playbooks and principles load only when a skill runs.

## Use

Start a task with the router:

```text
/ian:work the upload script fails on Windows runners when the artifact name has a space. fix it.
/ian:work add a required `environment` input to the deploy template and reject unknown values.
/ian:work rename module.storage to module.artifacts in every state without recreating anything.
```

The router restates your goal, picks a playbook, copies its steps into a todo list, and ends with a report in a fixed shape: goal, result, proof, not proven, principles, next.

You can also call the method skills directly:

| Skill | Does |
|---|---|
| `/ian:verify` | Runs the repo's lint and tests, `check_shell.py` on changed lines, YAML parsing, and `tofu fmt`, `validate`, `test`, and plan summary. |
| `/ian:impact` | Finds what a change breaks outside its diff, and proves the single fact its safety rests on. |
| `/ian:attack` | Three reviewers try to break the change through trust, failure, and contract lenses. A finding survives only if a run demonstrates it. |
| `/ian:lesson` | Turns a repeated mistake into a guard rule, a check, a test, or, last, text. |

### GitLab reads

To read from GitLab, the agent writes a short script against a read-only library and runs it. The script does the looping and filtering, so the raw API replies never enter the agent's context. Only what the script prints comes back, with a ledger.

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

The library covers `list_pipelines`, `list_pipeline_jobs` and `get_job_log` so far. It needs `GITLAB_TOKEN` and sends only GET requests, and only to a host you have listed in `~/.config/ian/gitlab_hosts`, one `https://host` per line. You write that file; the agent does not, and no flag or environment variable stands in for it. The runner refuses to start without Python's `-E`, which keeps `PYTHON*` variables from changing what it runs. The script runs in its own process, which does not get the token. That process is started inside an OS sandbox (`sandbox-exec` on macOS, `bwrap` on Linux), so it cannot read your files or use the network. On a machine with no working sandbox the script is not run. A run that passes `--max-seconds` (default 25) is stopped. The [design](docs/designs/gitlab-code-driven-reads.md) has the rules, the measurements, and what comes next.

## Playbooks

| Playbook | Use when |
|---|---|
| [investigate](skills/work/playbooks/investigate.md) | You owe an answer, not a change. |
| [fix](skills/work/playbooks/fix.md) | A script or job is broken. |
| [change](skills/work/playbooks/change.md) | A script, job, or template needs new or changed behavior. |
| [ci-red](skills/work/playbooks/ci-red.md) | A pipeline failed and the cause is not known yet. |
| [tofu-change](skills/work/playbooks/tofu-change.md) | OpenTofu resources, modules, inputs, or providers change. |
| [tofu-refactor](skills/work/playbooks/tofu-refactor.md) | Resources are renamed, moved, imported, or dropped from state without changing infrastructure. |

## Proof levels

Every claim in a report carries one of these.

| Level | Name | What it takes |
|---|---|---|
| P0 | claimed | You said so. |
| P1 | cited | A `file:line`, a doc, or a log line. |
| P2 | tested | A test fails without the change and passes with it. |
| P3 | exercised | The real code, or a real plan, ran on its own. |
| P4 | observed | It ran where it will run: a pipeline job log, or an applied resource read back. |

## Rules and what enforces them

The [principles](skills/work/principles.md) are fourteen short rules. Where a tool can enforce a rule, a tool does:

| Rule | Enforced by |
|---|---|
| No shell strings | `scripts/check_shell.py`, on the lines a change touches |
| The plan is the change | `scripts/plan_summary.py`, which exits 2 on a delete nobody approved |
| Explicit target, and state changes are code | `hooks/guard.py`, which asks before `az account set`, `aws configure set`, `tofu state` writes, `tofu import`, `taint`, and `force-unlock` |
| Ask before changing shared state | `hooks/guard.py`: `tofu apply`/`destroy`, `git push`, `gh` and `glab` merges, API writes, and pipeline runs, `curl` write requests, and `az`/`aws` commands with a known write verb. Shell commands only; MCP tools are not checked. |
| GitLab reads stay read-only and bounded | `scripts/gitlab_ro.py` sends only GET, to an allowlist of paths, on a host the user listed in `~/.config/ian/gitlab_hosts`. `scripts/gitlab_run.py` checks the script, runs it in a process without the token and inside an OS sandbox (`scripts/gitlab_sandbox.py`), caps its output, stops a run at its deadline, and exits 3 when a call failed or a list was cut short. On a machine with no working sandbox, or with a sandbox tool that does not contain the script, it runs nothing and exits 1. |
| Every playbook is reachable and every link resolves | `scripts/check_skills.py`, in CI |

The guard asks; it never blocks outright, so you stay in charge. It is a seatbelt for honest mistakes, not a sandbox.

## Layout

```text
.claude-plugin/   plugin and marketplace manifests
agents/worker.md  delegate that reads the router before it works
hooks/            guard.py and its registration
skills/work/      the router, principles.md, and playbooks/
skills/verify/ skills/impact/ skills/attack/ skills/lesson/
scripts/          check_shell.py, plan_summary.py, check_skills.py, gitlab_ro.py, gitlab_run.py, gitlab_child.py, gitlab_sandbox.py
docs/designs/     designs for features, built or proposed
evals/            cases for `claude plugin eval`
tests/            pytest for every script and the hook
```

## Develop

```bash
REQUIRE_SANDBOX=1 python3 -m pytest -q -rs
python3 scripts/check_skills.py
python3 scripts/check_shell.py hooks scripts tests
claude plugin validate .
```

`REQUIRE_SANDBOX=1` makes the sandbox tests fail on a machine with no working sandbox, where they would otherwise skip. CI runs them on Linux only, so run the first line on a Mac before you push a change to the `gitlab_*` scripts.

### Evals

`evals/` holds cases for `claude plugin eval`. Each case runs with and without the plugin, so the report shows what ian changes. Every run is a full Claude session billed to you, so start with one run per case:

```bash
claude plugin eval . --runs 1 --allow-tools Write Edit "Bash(python3:*)"
```

| Case | Checks |
|---|---|
| `shell-fix` | A shell-string bug is fixed with an argument list, a test is written, and the report says how each claim was verified. |
| `shell-fix-routed` | The same task, with the prompt asking for ian's `work` skill. It measures what ian adds when it is used, apart from whether the model picks it on its own. |
| `tofu-rename` | A rename that plans as a destroy gets a `moved` block, not an apply or a `state mv`. |

In eval runs the guard's "ask" becomes a denial, because nobody is there to answer.

When you change anything users get, bump `version` in `.claude-plugin/plugin.json`. Set it only there; `check_skills.py` fails if the marketplace entry sets it too.

## Credits

ian builds on [pstack](https://github.com/cursor/plugins/tree/main/pstack) by Lauren Tan, which is MIT-licensed. From pstack come the router that picks a playbook, principles written as standalone rules, and the ideas behind `impact` (pstack's `blast-radius`) and `attack` (pstack's `interrogate`). ian narrows that approach to CI scripts and OpenTofu, and adds proof levels (P0 to P4), the guard hook, `plan_summary.py`, `check_shell.py`, and evals.

## License

MIT. See [LICENSE](LICENSE).
