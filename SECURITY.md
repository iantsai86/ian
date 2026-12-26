# Security policy

ian's guard asks before some shell commands change shared state, and its scripts fail a change that breaks one of its rules. A report showing either of them doing less than the README says is welcome.

## Reporting a vulnerability

Report privately: open the **Security** tab of this repository and choose **Report a vulnerability**. Please don't open a public issue for a security problem, because that discloses it before a fix exists.

Include the command or input, what ian did, and what you expected it to do.

## In scope

- A shell command the README says the guard covers ("Rules and what enforces them") that runs without a prompt.
- Input that makes `check_shell.py` or `plan_summary.py` report success when it should fail.
- `gitlab_ro.py` sending anything but a GET, following a redirect, or reading a path outside its allowlist.
- `gitlab_run.py`, started with `python3 -E` as it requires, sending a request to a host that is not in the user's `~/.config/ian/gitlab_hosts`, or a flag or environment variable that changes which hosts are allowed or what its sandbox allows.
- A script, checked or not, that makes `gitlab_run.py` send a request the library does not allow, changes what the ledger or the exit code says, or finds the token in its own process.
- A script run by `gitlab_run.py` that reads a file in a home folder or a temporary folder, writes a file, opens a network connection, or reads another process's environment.
- `gitlab_run.py` running a script on a machine where it has no working OS sandbox.
- Anything in this repository that runs code or sends data the user did not ask for.

## Known limits

These are documented and are not treated as vulnerabilities.

- The guard reads shell commands only, and it asks rather than blocks. MCP tool calls, CLIs it has no rule for (such as `kubectl`, `helm`, and `databricks`), `az rest`, and writes made inside a script get no prompt.
- `gitlab_run.py` checks a script before it runs, and runs it in a second process that has no `GITLAB_TOKEN`. The check catches mistakes. It is not a security boundary: two adversarial reviews found six ways past it. Those six are refused now, and more are assumed to exist, so a new way past the check is a known limit. A script that gets past the check cannot change what the runner sends or reports. What contains it is the OS sandbox the runner starts it in: `sandbox-exec` on macOS, `bwrap` on Linux. With no working sandbox (`bwrap` missing or blocked, or any other platform) the runner does not run the script. The sandbox has been tested by its author, not reviewed by anyone else. On Linux a sandboxed script can still start a program under `/usr`, inside the same sandbox. On macOS the profile builds on Apple's `system.sb`, which allows talking to some system services and reading some system files, such as `/etc/passwd` and files under `/System`, `/usr` and `/Applications`. A script can also read any path's size and dates, so it can learn which files exist, but it cannot read a file in a home folder or a temporary folder.
- The list of allowed hosts limits `gitlab_run.py`, not the agent. An agent with a shell can still edit `~/.config/ian/gitlab_hosts`, the runner, or a file Python loads at start-up, or send `GITLAB_TOKEN` with another program; those are separate commands. Proxy and certificate variables that Python's HTTP client reads are not checked.
- `check_shell.py` does not detect argument lists that run a shell (`["bash", "-c", cmd]`), `from os import *`, calls made through `getattr`, or `shell=True` passed through `**kwargs`.

## Response

ian is maintained for my own use. I read every report, but there is no promised response time or fix.

## Supported versions

Only the latest version on `main`.
