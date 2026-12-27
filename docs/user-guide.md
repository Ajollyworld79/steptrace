# steptrace user guide

steptrace reads the session logs your coding agents already write: Claude Code, Codex, omp, Pi, GitHub Copilot (agent mode in VS Code, and Copilot CLI), Google Antigravity and Gemini CLI. With them it can show you what an agent did step by step, rebuild your files as they were after any step, and find the step that broke a test. It runs on your machine only: no setup in the agent, no model calls, and your repositories are never touched. Rebuilds happen in separate clones under `~/.steptrace`.

Everything works in two places with the same names: the web UI (`steptrace ui`) and the terminal (`steptrace <command>`). This guide names both, e.g. **Timeline** / `steptrace show`. You can read it in the repository (`docs/user-guide.md`) or under **Guide** in the UI.

## Getting started

Install it with [uv](https://docs.astral.sh/uv/) (Python is installed automatically), or with pipx or pip on Python 3.13 or newer. On PyPI it is called `agent-steptrace`; the command is `steptrace`:

```sh
uv tool install agent-steptrace    # or: pipx install agent-steptrace, or: pip install agent-steptrace
steptrace demo               # a sample repository plus a recorded 53-step agent session
steptrace bisect demo --test "python3 -m unittest -q"
steptrace ui                 # the same in the browser
```

From a clone of the repository, prefix the commands with `uv run`. The first `uv run steptrace ui` there builds the web UI, which needs [Node.js](https://nodejs.org) 24 or newer; every command also works in the terminal without it.

steptrace runs on macOS, Linux and Windows. On Windows, install [Git for Windows](https://gitforwindows.org/): bisect runs test commands in its Git Bash, because agents write bash (Claude Code on Windows uses the same shell). Write `python` instead of `python3` in the demo command there.

The demo is a small invoicing tool. The user asks the agent to stop float drift, the agent changes the money code in a way that truncates, runs only some of the tests and reports "Tests pass". `bisect` points at the step that broke it. In the UI: open **Demo**, press **Run**, then **Open the timeline**, then **Bisect**. The test command is already filled in.

Then try it on your own work: **All sessions** / `steptrace ls`.

## The web UI and logging in

`steptrace ui` serves the UI at http://127.0.0.1:8770 (or a free port if that one is taken) until you stop it with Ctrl+C in that terminal. Because the UI can run shell commands (bisect runs your test command), it only answers browsers that have logged in. There are two ways in:

- **The link.** Starting `steptrace ui` opens your browser with a login link that works once, within 2 minutes. After that, the plain address works in that browser, also after restarts. If you started the server with `--no-browser` or in the background, use the link it prints: `http://127.0.0.1:8770/?token=` followed by the contents of `~/.steptrace/ui-token`.
- **A password.** Under **Account** (or with `steptrace password` in a terminal) you choose a user name and password. Other browsers then get a login window. There is no default password: only someone who already has access can set one.

**Log out** (under **Account**) ends that browser's login. Changing the password, or deleting `~/.steptrace/ui-token`, logs every browser out. After 5 wrong passwords from one address, its logins are locked for 30 seconds, and after 10 wrong passwords in all, every login waits longer and longer (up to 15 minutes). To use the UI from another machine, start it with `steptrace ui --host 0.0.0.0`. This requires a password and runs over plain HTTP, so prefer an SSH tunnel or a proxy with TLS.

## Words used in steptrace

- **Session:** one conversation with an agent, from its log file. Each has an id. Commands accept `latest`, `demo`, a full id such as `codex:019e…`, or any unique start of the id. `steptrace ls` shows short ids that are always unique.
- **Step:** one numbered entry in a session:
  - **user:** a message you wrote.
  - **assistant:** a reply from the agent.
  - **reasoning:** the agent's thinking, when the log has it.
  - **tool:** a tool call, such as an edit, a shell command or a file read.
  - **file change:** a change to a file, when it is logged apart from the tool call that made it.
  - **event:** something else that happened, such as a compaction of the context.
- **Subagent steps** are marked `·sub`. omp's `task` tool and Claude Code's sidechains run other agents. Their file changes and shell commands appear in the parent's timeline, prefixed with the subagent's name.
- **Opaque step:** a step that may have changed files without the log saying how. Shell commands and code execution are opaque. steptrace never guesses what they did, and it tells you when one of them may explain a problem.
- **Base commit:** the commit the session started from:
  - **Codex** records it.
  - **Claude Code and omp:** steptrace uses the last commit before the session started.
  - **Uncommitted changes you had at that moment** are not in the base, so the first edits of such files can show up as mismatches.
- **State:** your repository as it was right after a step that changed files. A rebuild replays every logged change on top of the base commit.

## Reading a session

**All sessions** / `steptrace ls` lists sessions newest first. Filter by agent (`--agent omp`) or by project folder (`--project myrepo`). The UI's session pickers search titles, projects and ids as you type.

**Timeline** / `steptrace show <id>` shows every step:
- **At the top:** the title, the agent and its version, the working folder, and counts of steps, tool calls, file changes, opaque steps and errors.
- **The filter box:** keeps only steps whose tool, text or file path contains what you type.
- **The kind buttons and the "edits only" switch:** narrow the list to some kinds of steps, or to steps that change files.
- **Choosing a step:** opens the full input, the result and the diffs of that step. In the terminal, use **Step details** / `steptrace step <id> <n>`.

Credentials in session logs are shown as `[REDACTED]` everywhere: in the terminal, in `--json` output and in the UI. That covers API keys, tokens, passwords, `Authorization` headers, passwords in URLs and private keys. Paths in your home folder are shown as `~/…`. Rebuilds still use the real text, so diffs apply exactly.

## The history of one file

**File history** / `steptrace history <file>` lists everything that changed a file, newest first: its commits, and what each of your requests made an agent do to it, in any session on this machine. It works without a test, for files that are deleted by now, and for files that were renamed in git. Run it in the project's folder, or give that with `--repo`. Open a change with `steptrace step <id> <n>`. Changes made by shell commands are not in it until they are committed, because the logs do not record them. If you have moved the project, older sessions are recognised by the folder's name, so another deleted project with the same name can show up too.

## Checking a rebuild

**Verify** / `steptrace verify <id>` rebuilds every file the session changed and checks each change against whatever the log can prove:
- **The patch applies:** each logged patch fits the file it was made for.
- **Logged content:** the content the agent logged before and after a change matches the rebuilt file.
- **Claude Code's file backups:** they match the rebuilt file at their time.
- **omp's change ledger:**
  - Its fingerprints of each file before and after every change match the rebuilt file.
  - Commits the agent made match the rebuilt files.

Each step that changes files gets a status:

| Status | Meaning |
|---|---|
| ok | The change was replayed and every check passed. |
| opaque | The step may have changed files unlogged (a shell command, for instance). |
| uncertain | The change could not be replayed exactly, e.g. the file's earlier content is unknown. |
| mismatch | A check failed. steptrace names the opaque steps that probably changed the file, or says that no logged step could have, which points at an edit made outside the agent or uncommitted changes at the start. |

A file whose content can no longer be known is marked unknown from that point on, rather than guessed. Snapshots that hold the full file, like Claude Code's backups and the agent's own commits, restore the rebuild to exact content.

**Checkout** / `steptrace checkout <id> <n>` creates a separate clone with the files as they were right after step `n`. It goes in `~/.steptrace/checkouts/` unless you pass `--dir`. Run `git diff` there to see everything the agent had changed by then.

## Finding what broke something that used to work

**What broke it?** / `steptrace why "<command>"` answers "this used to work, why doesn't it now?". Run it in the project's folder, with a command that fails. You need not know when it broke, or whether you or an agent did it:
1. **Now:** it runs the command on the code as it is, including changes that are not committed. If it passes there, the cause is something git does not track.
2. **Back in time:** it looks for an older commit where the command passes. A session that ran the same command successfully tells it where to start; otherwise it looks 1, 2, 4, 8 … commits back.
3. **The commit:** it searches between the two, like `git bisect`, also through merged branches.
4. **The step:** it bisects the sessions that changed the same files just before, and names the step when a session's log shows the test breaking there. Otherwise the answer is the commit, or the change that is not committed yet.

**If no test shows the bug,** write a small test or script in the project. It need not be committed: steptrace puts it into the older commits. If a committed test never passed in the older commits, they are tried again with today's version of it.

**Your files stay as they are.** The search happens in a clone, so changes you have not committed are safe. That is the difference from `git checkout` or `git bisect` in your own folder, which can overwrite them.

The clone has only what git knows, so use `--setup "npm ci"` or similar when the command needs installed dependencies. Commits that lack a tool or package today's code has are skipped, not blamed. `--runs` and `--timeout` work as in bisect, and `--repo <path>` names the project's folder when you are not in it. Agent sessions are read from this machine; commits made elsewhere are found, but not their steps.

## Finding the step that broke a test

When you already know which session did it, search only that one.

**Bisect** / `steptrace bisect <id> --test "<command>"` rebuilds the repository at the states between the start and the end of the session and runs your test there. It tests about log₂ of the states (a session with 130 file changes needs about 8 runs) and reports the first step after which the test fails. It also shows:
- **The culprit's diff.**
- **What led to it:** your last message before it, and the agent's last reply and reasoning.
- **Every state it tested,** with the result.

In the UI, each tested step turns green or red on the timeline while bisect runs.

**Picking the test command.** **Test commands** / `steptrace tests <id>` suggests commands. The ones the agent ran itself come first, then the ones the repository declares: `package.json`, pytest, `Makefile`, or the build file of Cargo, Go, Maven, Gradle, .NET, Swift, RSpec, PHPUnit, Elixir, sbt or Deno. Any other command works too: bisect only looks at the exit code, so the language does not matter. The UI fills in the first suggestion. The command runs in a clone, from the session's folder:
- **Exit code 0:** the state is good.
- **Exit code 125:** the state is skipped, as with `git bisect`. A run that times out is skipped too.
- **Any other exit code:** the state is bad.

**Options:**
- **`--setup "<command>"`:** runs before the test in every state, e.g. `uv sync` or `npm ci`. Build output stays in the clone between states; if your build does not notice deleted source files, clean it here, e.g. `rm -rf out`.
- **`--runs 3`:** runs the test three times per state, and the majority wins. Use it for flaky tests; flaky states are marked.
- **`--timeout 600`:** seconds per run (default 300).
- **`--linear`:** tests every state and reports every point where the test broke or was fixed, not just the first. Use it when a test breaks, gets fixed and breaks again.
- **`--repo <path>`:** the repository, if it has moved since the session.

**Reading the result:**
- **First bad step #N:** the test passes after the step before it, and fails after #N.
- **No failure:** the test passes at the end, so there is nothing to find.
- **Fails at start:** the test already fails at the base commit, and in the later states bisect tried. (A test that the session itself added also fails at the base commit; bisect then looks for a state where it passes and finds the step that broke it after that.) Fix the command, or add a `--setup`, first. If a tool or package is missing from the clone, a warning names it.
- **Inconclusive:** too many states were skipped to decide.

Read the warnings. Bisect tells you when:
- **An opaque step ran between the last good and the first bad state.** The real cause may be that step.
- **A file could not be rebuilt exactly in a tested state.** The failure may then come from the rebuild, not from the agent.
- **The test fails differently at the culprit than at the end.**

Results are cached per state and command, so running bisect again is quick. The last line prints the folder of the clone, so you can rerun any state by hand.

### Passing the result on

`steptrace bisect <id> --test "<command>" --markdown` prints the result as a Markdown report: how the test fails, the culprit's diff, what led to it, the warnings and what to do next. In the UI, open **Report for an issue or your agent** and copy it. Use it to:
- **File an issue:** paste it.
- **Have an agent fix it:** paste it into the agent's chat, or save it with `> report.md` and ask the agent to read that file and fix the bug. An agent that can run shell commands can also run the command itself.

**Teach your agent to do it all.** steptrace comes with a skill: instructions your agent loads when you ask something like "this used to work, why doesn't it now?". It then finds the change and fixes the bug on its own. Save it with the buttons under **Agent skill** in the UI, or:

```sh
steptrace skill --save-for claude-code    # ~/.claude/skills
steptrace skill --save-for other-agents   # ~/.agents/skills: Codex, Copilot, Antigravity, Gemini CLI, omp and Pi
steptrace skill --check                   # is it saved, and is it this version?
```

After you upgrade steptrace, save it again to update it. A skill file you have changed yourself is only overwritten with `--replace`. `steptrace skill` alone prints it, to put anywhere else, e.g. in a repository's `.agents/skills/steptrace/SKILL.md`.

Recognised credentials are masked and your home folder is shown as `~`, but the report quotes your code, your messages and the agent's. Read it before you post it publicly.

## Sessions whose repository has moved

steptrace finds a session's repository by its working folder. If you have moved it, steptrace looks for a folder with the same name in your home folder (or in `STEPTRACE_REPO_SEARCH`, a list of folders separated by `:`, or `;` on Windows) and remembers what it finds in `~/.steptrace/repos.json`. Otherwise, pass `--repo <path>` once, or fill in **Repository path** in the UI, and it is remembered too.

## Agent notes

Claude Code, Codex, GitHub Copilot in VS Code and Google Antigravity are the core agents: problems with them are fixed first. The others are best effort and may lag behind when their logs change.

- **Claude Code** (`~/.claude/projects`): edits come with patches and often the file before them. Claude Code's own file backups serve as extra checks.
- **Codex** (`~/.codex/sessions`): patches per file change, and the session records its base commit. Guardian and subagent threads are listed as sessions of their own.
- **omp** (`~/.omp/agent/sessions`):
  - **Edits:** line-numbered diffs, usually with the whole file before and after.
  - **Subagents:** listed as their own sessions, and merged into the parent's timeline.
  - **Change ledger:** omp keeps one per session (`changes.jsonl`). It checks every change by fingerprint, rebuilds changes made by shell commands (newer omp versions) and treats the agent's commits as exact snapshots.
  - **Old sessions** from before omp recorded its version are reported as an untested version.
- **Pi** (experimental: tested on synthetic sessions only): omp's origin, with the same log format. Edits come with line-numbered diffs; there is no change ledger. Pi does not log its version.
- **GitHub Copilot in VS Code**: the chat, plus VS Code's own record of every edit (`chatEditingSessions`): each file's content when a request first edited it, and every edit after that. So every change is rebuilt exactly and checked against VS Code's copy. A file that changed between two requests (you pressed Undo, edited it yourself or a formatter ran) shows as a step of its own, **Changed outside the chat**. Chats opened without a question are not listed.
- **GitHub Copilot CLI** (experimental: tested on synthetic sessions only): `edit` logs the replaced and the new text, `create` the whole file, and `apply_patch` a patch; the rebuild applies them in order.
- **Google Antigravity** (`~/.gemini/antigravity-cli/brain` for `agy`, `~/.gemini/antigravity/brain` for the app): edits log the exact old and new text, or the whole file when it is written new. The workspace comes from Antigravity's own list of conversations. Antigravity does not log its version.
- **Gemini CLI** (experimental: tested on synthetic sessions only): edits log the whole file before and after. Gemini deletes sessions after 30 days by default, and does not log its version.

If a session does not parse or rebuild as you expect, `steptrace doctor --json` describes it without titles, paths or content, so you can attach it to an issue.

## Where sessions are read from

**Session folders** / `steptrace folders` lists every folder steptrace reads sessions from, where it got each one, and how many sessions are in it. steptrace finds the agents' folders by itself, on macOS, Linux and Windows:

| Agent | Default | Moved with |
|---|---|---|
| Claude Code | `~/.claude/projects` (and `~/.config/claude/projects`, used by some versions) | `CLAUDE_CONFIG_DIR` |
| Codex | `~/.codex/sessions` and `~/.codex/archived_sessions` | `CODEX_HOME` |
| omp | `~/.omp/agent/sessions` | `PI_CODING_AGENT_DIR`, `PI_CODING_AGENT_SESSION_DIR` |
| Pi | `~/.pi/agent/sessions` | `PI_CODING_AGENT_DIR`, `PI_CODING_AGENT_SESSION_DIR` |
| Copilot in VS Code | `workspaceStorage` and `globalStorage/emptyWindowChatSessions` in VS Code's User folder (`~/Library/Application Support/Code/User` on macOS, `%APPDATA%\Code\User` on Windows, `~/.config/Code/User` on Linux), also for VS Code Insiders | `VSCODE_PORTABLE` |
| Copilot CLI | `~/.copilot/session-state` | `COPILOT_HOME` |
| Antigravity | `~/.gemini/antigravity-cli/brain`, `~/.gemini/antigravity/brain`, `~/.gemini/antigravity-ide/brain` | |
| Gemini CLI | `~/.gemini/tmp` | `GEMINI_CLI_HOME` |

After a move, the old default folder is still read when it exists, so older sessions stay listed. omp and Pi share their settings (omp started as a copy of Pi): when one of them is set, the folder goes to whichever of `omp` and `pi` is installed, and to omp when both are. Add Pi's folder on the page if it is missing. VS Code started with `--user-data-dir` keeps its chats in that folder's `User/workspaceStorage`; add it the same way.

The agents' settings only reach steptrace when it runs with the same environment, for example from the shell where they are set. A scheduled job or a UI started some other way does not get them. For those cases, and for logs kept anywhere else (`omp --session-dir`, a backup, another machine's logs), add the folder: choose the agent and fill in **Add** on the page, or run `steptrace folders --agent codex --add <folder>`. You can give the agent's own folder (`~/.codex-work`); steptrace picks the subfolder the logs are in. Added folders are saved in `~/.steptrace/folders.json` and can be removed again with **Remove** or `--remove <folder>`.

## Health checks

**Doctor** / `steptrace doctor` shows how well steptrace understands each session:
- **The agent version,** and whether that version has been tested.
- **Unknown entry types or fields,** which happen when an agent changes its log format.
- **Unreadable lines and warnings.**

With `--verify` it also rebuilds every session. Its output contains no titles, paths or content, so you can share it in a bug report.

Agents change their log formats when they update. `scripts/canary.py` checks the newest session of each agent and exits 1 when something is new. Run it daily (cron on Linux, a launchd agent on a Mac, Task Scheduler on Windows) to hear about it the day it happens.

## Files and settings

Everything steptrace writes lives in `~/.steptrace`; set `STEPTRACE_HOME` to use another folder.

| Path | What |
|---|---|
| `cache/` | Parsed sessions and rebuilds, so the second look is fast. Safe to delete. |
| `bisect/`, `checkouts/` | The clones bisect and checkout work in. Safe to delete. |
| `blobs/` | File contents from rebuilds. Safe to delete. |
| `demo/` | The demo repository and session. |
| `repos.json` | Where moved repositories are now. |
| `folders.json` | Session folders you added (see [Where sessions are read from](#where-sessions-are-read-from)). |
| `ui-token`, `ui-auth.json`, `ui-sessions.json` | The UI's login secret, password hash and logged-in browsers. Delete `ui-token` to log every browser out. |

`STEPTRACE_CLAUDE_PROJECTS`, `STEPTRACE_CODEX_SESSIONS` and `STEPTRACE_OMP_SESSIONS` replace the folders steptrace finds by itself, for one run (added folders are still read).

## Troubleshooting

- **"No session matches":** use `steptrace ls` to see the ids. A prefix must match exactly one session.
- **A session is missing from the list:** open **Session folders** to see where steptrace looks, and add the folder the agent wrote it to.
- **"Repository not found":** the repository has moved. Pass `--repo <path>` once.
- **"ran outside a git repository":** the session's folder is not a git repository (for example `/tmp`), so there is no base to rebuild from.
- **The UI says the browser is not logged in:** open the login link (see [The web UI and logging in](#the-web-ui-and-logging-in)), or log in with your password.
- **Port 8770 is in use:** steptrace picks a free port and prints it. Use `--port` to choose one.
- **A bisect that always fails:** check that the command passes at the base commit with **Checkout** at the first step, and add `--setup` for dependencies.

## All commands

| UI page | Terminal | What it does |
|---|---|---|
| Demo | `steptrace demo` | Creates the demo repository and session. |
| Guide | — | This guide (`docs/user-guide.md`). |
| All sessions | `steptrace ls` | Lists sessions, newest first. |
| Timeline | `steptrace show` | One session, step by step. |
| Step details | `steptrace step` | One step in full: input, result and diffs. |
| What broke it? | `steptrace why` | Finds what broke a test that used to pass: the commit and the agent's step. |
| File history | `steptrace history` | Who changed a file, when and why, across commits and sessions. |
| Bisect | `steptrace bisect` | Finds the first step of one session after which a test fails. |
| Test commands | `steptrace tests` | Suggests test commands for bisect. |
| Checkout | `steptrace checkout` | The repository as it was right after a step, in a separate clone. |
| Verify | `steptrace verify` | Rebuilds a session's files and checks them. |
| Doctor | `steptrace doctor` | How well each session is understood. |
| At the foot of the menu | `steptrace version` | The installed version. |
| Session folders | `steptrace folders` | Where sessions are read from; add or remove folders. |
| Account | `steptrace password` | Sets the UI's password; log out in the UI. |
| — | `steptrace ui` | Starts the web UI; Ctrl+C stops it. |

Add `--json` to any command for machine-readable output, and `--help` for its options.
