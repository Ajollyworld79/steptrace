# steptrace

**It used to work. Find what broke it, without touching your work.** `git bisect` for your coding agent's sessions.

A coding agent works through 100–200 steps, reports "tests pass", and something is broken. steptrace reads the session log the agent already wrote, rebuilds your repository as it was after any step (in a separate clone; your repository is never touched), and finds the first step after which your test fails. It needs no setup in the agent and makes no model calls; everything runs on your machine, so you can install it after things broke.

**Your work is safe.** Looking for a bug with `git checkout` or `git bisect` in your own folder can overwrite changes you have not committed, and coding agents do it: in one of our [tests](https://github.com/Ajollyworld79/steptrace/blob/main/docs/benchmark.md), an agent without steptrace wiped out 4,300 changed lines that way. steptrace searches in clones of its own and only reads your repository.

**When to use it:** whenever something used to work and the cause is not obvious: the session was long, the agent goes in circles, or something broke without anyone noticing when. If the error already shows the cause, you do not need it. With the [skill](https://github.com/Ajollyworld79/steptrace/blob/main/docs/user-guide.md#finding-the-step-that-broke-a-test) saved, your agent can reach for it by itself.

## Try it in 30 seconds

You need git. Install steptrace in one of these ways:

```sh
uv tool install agent-steptrace    # with uv, which also gets Python for you
pipx install agent-steptrace       # with pipx and Python 3.13 or newer
pip install agent-steptrace        # with pip and Python 3.13 or newer, best in a virtual environment
```

[uv](https://docs.astral.sh/uv/) is the easiest, but not required. On PyPI the package is called `agent-steptrace`; the command is `steptrace`. Then try the demo:

```sh
steptrace demo               # a small repo plus a recorded 53-step Claude Code session
steptrace bisect demo --test "python3 -m unittest -q"
```

On your own project, ask why a test that used to pass now fails:

```sh
steptrace why "pytest tests/test_login.py"
```

You need not know when it broke. `why` searches your commits and the changes you have not committed yet, and when an agent did it, names the step. If no test shows the bug, write a small one first; it need not be committed.

On Windows, write `python` instead of `python3`, and install [Git for Windows](https://gitforwindows.org/). To run it from a clone instead, see [Development](#development).

In the demo, the user asks the agent to stop float drift in an invoicing tool. The agent switches to whole øre with `int(amount * 100)`, which truncates, runs only the CLI tests and reports "Tests pass". `bisect` tests 6 of the session's states in about a second and prints:

- **The culprit:** step #44, with its diff.
- **The request:** the user's message that led to it.
- **The reasoning:** the agent's thinking right before it.

![steptrace bisect on the demo session](https://raw.githubusercontent.com/Ajollyworld79/steptrace/main/docs/media/bisect-cli.svg)

The same in the browser: `steptrace ui`. Open **Demo**, then the timeline, and press **Bisect**; the test command is already filled in. Each tested step turns green or red while the bisect runs:

![Live bisect in the web UI](https://raw.githubusercontent.com/Ajollyworld79/steptrace/main/docs/media/bisect-ui.gif)

To look inside one session of your own: `steptrace ls`, then `steptrace tests <id>` for the test commands the agent itself ran, then `steptrace bisect <id> --test "<command>"`. The [user guide](https://github.com/Ajollyworld79/steptrace/blob/main/docs/user-guide.md) explains every page and command; it is also under **Guide** in the UI.

## What it does

Every command works the same in the terminal and in the web UI.

| Command | What it does |
|---|---|
| `ls`, `show`, `step` | Sessions, newest first; a session's timeline of messages, tool calls and file changes; one step in full with its diffs. |
| `why "<cmd>"` | What broke a test that used to pass: the commit or uncommitted change, found through the git history, and the step of the agent session that made it when a log shows it. |
| `history <file>` | Who changed a file, when and why: its commits, and what each request made an agent do to it, across all sessions. |
| `bisect <id> --test "<cmd>"` | The first step after which the test fails, with its diff, the user's request and the agent's reasoning. It warns when unlogged shell commands in between, or files it could not rebuild exactly, could be the real cause. `--runs`, `--setup`, `--timeout` and `--linear` cover flaky, slow and non-monotonic tests. |
| `skill` | A skill for your coding agent: ask it "what broke the tests?" and it runs steptrace and fixes the bug itself. |
| `tests <id>` | Test commands to bisect with: the ones the agent ran most, then those the repository declares (`package.json`, pytest, `Makefile`, Cargo, Go, Maven, Gradle, .NET and more). Any command works, in any language: bisect only looks at its exit code. |
| `checkout <id> <step>` | The repository as it was right after a step, in a separate clone; `git diff` there shows what the agent changed. |
| `verify <id>` | Rebuilds every file and checks it against everything the log can prove. Each step is ok, opaque (a shell command could have changed files unlogged), uncertain or mismatch, with the likely cause named. |
| `doctor [--verify]` | How well each session is understood. The JSON has no titles, paths or content, so it can go in a bug report. |
| `folders` | Where sessions are read from; add folders the agents' defaults miss. |
| `demo` | A sample repository and session to try all of it on. |

## Supported agents

steptrace finds each agent's logs by itself on macOS, Linux and Windows, also when moved with the agent's own setting (`CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `PI_CODING_AGENT_DIR`, `COPILOT_HOME`, `GEMINI_CLI_HOME`).

**Core agents** are tested on real sessions, and problems with them are fixed first:

| Agent | What the log gives the rebuild | Status |
|---|---|---|
| Claude Code | Patches, often the file before them, and Claude Code's own file backups as extra checks | Tested on real sessions |
| Codex | Patches per file change and the base commit | Tested on real sessions |
| GitHub Copilot, agent mode in VS Code | VS Code's own record of every edit and of each file before a request changed it, so every change is exact and checked | Tested on real sessions |
| Google Antigravity (`agy`, the app and the IDE) | The exact text of each edit | Tested on real sessions of `agy` and the app; the IDE is untested |

**Best effort:** these work today, but may lag behind when their logs change. Fixes are welcome.

| Agent | What the log gives the rebuild | Status |
|---|---|---|
| [omp](https://github.com/can1357/oh-my-pi) | Line-numbered diffs, subagents merged into the timeline, and a change ledger that fingerprints every change, rebuilds shell commands' changes and marks the agent's commits | Tested on real sessions |
| [Pi](https://github.com/badlogic/pi-mono) | Line-numbered diffs (omp's format) | Experimental: tested on synthetic sessions only |
| GitHub Copilot CLI | Replaced and new text per edit, whole files, and patches | Experimental: tested on synthetic sessions only |
| Gemini CLI | The whole file before and after each edit | Experimental: tested on synthetic sessions only |

The [user guide](https://github.com/Ajollyworld79/steptrace/blob/main/docs/user-guide.md#agent-notes) says more about each. Logs change when agents update; adapters are driven by declarative specs (`src/steptrace/adapters/specs/*.toml`) and report unknown entry types and fields instead of failing. Reports of sessions that do not parse or rebuild are very welcome; `steptrace doctor --json` output is safe to share.

## Privacy and the web UI

Everything stays on your machine. Session logs are full of credentials, so everything steptrace shows (terminal, `--json`, web UI) has them masked as `[REDACTED]`: known token formats (Anthropic, OpenAI, GitHub, AWS, Slack, Stripe and more), secret-named assignments, `Authorization` headers, URL passwords and private keys. Paths under your home directory are shown as `~`. Rebuilds still use the real log, so diffs apply exactly.

`steptrace ui` serves the UI at http://127.0.0.1:8770 until you stop it with Ctrl+C in that terminal. Because bisect runs your test command, the UI only answers browsers that have logged in:

- **The login link:** starting `steptrace ui` opens the browser with a login link that works once. After that, the plain address works in that browser, across restarts; **Log out** ends it.
- **A password:** `steptrace password`, or **Account** in the UI, sets a user name and password for other browsers. There is no default password; only someone who already has access can set one. It is stored as a scrypt hash, and wrong attempts lock and then slow down logins.
- **The network:** `steptrace ui --host 0.0.0.0` serves beyond this machine and requires a password. It is plain HTTP, so prefer an SSH tunnel or a proxy with TLS.

Everything steptrace stores lives in `~/.steptrace`, readable by you only. Changing the password or deleting `~/.steptrace/ui-token` logs every browser out. [SECURITY.md](https://github.com/Ajollyworld79/steptrace/blob/main/SECURITY.md) describes what steptrace protects against and how to report a vulnerability.

## Development

Requires uv and Node.js 24+.

```sh
git clone https://github.com/Ajollyworld79/steptrace && cd steptrace
uv sync                                 # Python env + dev tools
(cd web && npm ci && npm run build)     # build the UI into the package
scripts/check.sh                        # everything CI runs: ruff, mypy, pytest, eslint, tsc, vitest, build, wheel
```

From a clone, run commands as `uv run steptrace <command>`; the first `uv run steptrace ui` builds the UI if it is missing.

To release, bump `version` in `pyproject.toml`, commit, and push a tag `v<version>`: `.github/workflows/release.yml` checks, builds and publishes to PyPI.

Every capability is an operation in `src/steptrace/operations.py`'s registry. The CLI and the HTTP API are generated from it, and the UI renders whatever the API lists, so a new operation shows up in all three; `tests/test_parity.py` fails if they drift apart. After changing an operation's input or output model, regenerate the UI types:

```sh
uv run python -m steptrace.openapi_export && (cd web && npm run gen:api)
```

UI development with hot reload:

```sh
uv run steptrace ui --port 8765 --no-browser --allow-origin http://localhost:5173
(cd web && npm run dev)   # open http://localhost:5173/?token=<token printed above>
```

To hear about an agent's log format change the day it happens, run `uv run scripts/canary.py` daily (cron, a launchd agent on a Mac, Task Scheduler on Windows). It checks the newest session of each agent on your machine and exits 1 on unknown entry types or fields, unparsable lines, or an untested agent version.

## Roadmap

steptrace does one thing: it finds the change that broke your code, from the git history and the logs that are already there. It is a tool to have around, for you or your agent to pick up when needed.

- **Now: reliability.** Rebuild more real sessions exactly, and keep up when a core agent changes its log format.
- **Next: there when needed.** Agents that reach for steptrace by themselves when they are stuck.
- **Maybe, if people ask for it:** an easier way to continue from the last good step.

## License

Apache License 2.0, see [LICENSE](https://github.com/Ajollyworld79/steptrace/blob/main/LICENSE). Copyright 2026
[Gustav Christensen](https://gustavchristensen.dev/).

You may use, change and redistribute steptrace, including in commercial products, as long as you
keep the [NOTICE](https://github.com/Ajollyworld79/steptrace/blob/main/NOTICE) file with its credit to the original project and mark the files you
changed. The license gives no permission to use the steptrace name beyond saying where the code
comes from, so a modified version may not be passed off as steptrace or as endorsed by its author.
