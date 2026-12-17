# Security policy

ian's guard asks before some shell commands change shared state, and its scripts fail a change that breaks one of its rules. A report showing either of them doing less than the README says is welcome.

## Reporting a vulnerability

Report privately: open the **Security** tab of this repository and choose **Report a vulnerability**. Please don't open a public issue for a security problem, because that discloses it before a fix exists.

Include the command or input, what ian did, and what you expected it to do.

## In scope

- A shell command the README says the guard covers ("Rules and what enforces them") that runs without a prompt.
- Input that makes `check_shell.py` or `plan_summary.py` report success when it should fail.
- `gitlab_ro.py` sending anything but a GET, following a redirect, or reading a path outside its allowlist.
- A script that `gitlab_run.py` accepts and that reads a file, opens a network connection of its own, or prints the token.
- Anything in this repository that runs code or sends data the user did not ask for.

## Known limits

These are documented and are not treated as vulnerabilities.

- The guard reads shell commands only, and it asks rather than blocks. MCP tool calls, CLIs it has no rule for (such as `kubectl`, `helm`, and `databricks`), `az rest`, and writes made inside a script get no prompt.
- `gitlab_run.py` checks a script before it runs, and runs it in a second process that has no `GITLAB_TOKEN`. The check is not a sandbox. One adversarial review found four ways past it; those are closed, and others may exist. A script that gets past the check cannot change what the runner sends or reports, but it runs as you: it can read files and run commands, and so could find the token elsewhere on the machine.
- `check_shell.py` does not detect argument lists that run a shell (`["bash", "-c", cmd]`), `from os import *`, calls made through `getattr`, or `shell=True` passed through `**kwargs`.

## Response

ian is maintained for my own use. I read every report, but there is no promised response time or fix.

## Supported versions

Only the latest version on `main`.
