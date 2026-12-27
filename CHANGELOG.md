# Changelog

## Unreleased

- New: `steptrace why "<command>"` finds what broke a test that used to pass, without knowing
  when it broke or in which session. It searches the git history and changes that are not
  committed yet, then names the step of the agent session that did it when a log shows it. The
  test can be a new one that is not committed. In the web UI it is **What broke it?**.
- New: `steptrace history <file>` shows who changed a file, when and why: the commits and what
  each request made an agent do to it, across all sessions. In the web UI it is **File history**.
- The skill now starts with `steptrace why`, so your agent no longer has to pick a session. Save
  it again to update it.
- The skill tells your agent never to search with `git checkout` or `git bisect` in your folder,
  where it can overwrite changes you have not committed.
- Progress lines are only printed in a terminal, so they no longer bury the result when an agent
  or a script runs steptrace. Reports cut large diffs earlier and say where to see the rest.
- Fixed: commands that failed in Codex sessions were shown as ok.
- Fixed: with an activated virtual environment that has the project installed in editable mode,
  bisect tested the code in your repository instead of the rebuilt one.

## 0.1.6

- The README makes clear that uv is optional: pipx and pip work too.

## 0.1.5

- Fixed: the web UI showed a session's folder with its first characters at the end, e.g.
  `steptrace/demo/invoice-tool./~`.
- The README and the guide say how to stop the web UI: Ctrl+C in its terminal.

## 0.1.4

- The skill now tells your agent to use steptrace whenever knowing which change broke something
  would help. It can also look for the bug in its own conversation. Save it again to update it.

## 0.1.3

- `steptrace bisect --markdown` prints a report to paste into an issue or give to the agent that
  has to fix the bug. The web UI has the same report with a copy button.
- Bisect now works with a test that the session itself added: it looks for a later state where
  the test passes, instead of stopping because it fails at the base commit.
- Google Antigravity sessions are supported: the `agy` CLI, the app and the IDE.
- A skill teaches your coding agent to find and fix a break with steptrace on its own.
  `steptrace skill --save-for claude-code` or `--save-for other-agents` saves it; the web UI has
  buttons for it and shows whether the saved one is up to date.
- Fixed: `steptrace ls` left out the session id, agent and size on terminals narrower than about
  140 characters.
- Fixed: the web UI went blank when you switched page before the previous one had finished
  loading.
- Fixed: in the web UI, the suggested test command stayed that of the previous session after
  you picked another one.
- When the `--setup` command fails, bisect says so and shows the end of its output.

## 0.1.2

Upgrade if you bisect Python or `make` projects: earlier versions could give a wrong answer there.

- Fixed: `steptrace bisect` could test old code and report that nothing was broken. Python's
  bytecode cache and older versions of `make` miss a change made within the same second; bisect
  now waits for the next second, which adds at most one second per tested state. Results
  cached by earlier versions are not reused.
- Fixed: with a test command from the project's own virtualenv, such as `.venv/bin/pytest`,
  bisect could import the code from your real repository instead of the rebuilt one.
- `steptrace tests` suggests commands for Maven, Gradle, .NET, Swift, RSpec, PHPUnit, Elixir,
  sbt, Deno, Playwright and more.
- When the test fails at the start because a tool or package is missing from the clone, bisect
  says so and suggests a `--setup` command.
- The warning that a test fails differently at the culprit than at the end now also works for
  unittest, Node.js, Go, Cargo, Maven, Gradle, .NET, RSpec, PHPUnit and XCTest.
- The PyPI page shows this changelog.

## 0.1.1

- Runs on Python 3.13 and 3.15 as well as 3.14.
- A running `steptrace ui` now always notices a replaced login token or password. On Windows,
  where file timestamps are coarse, the old one could keep working.
- The README says that `pip install agent-steptrace` works too.

## 0.1.0

First release.

- `steptrace ls`, `timeline` and `show` read the session logs of Claude Code, Codex, omp and
  GitHub Copilot in VS Code. Pi, Copilot CLI and Gemini CLI are experimental.
- `steptrace checkout` rebuilds the repository as it was after any step, and `steptrace verify`
  checks the rebuilt files against what the log can prove.
- `steptrace bisect` finds the first step after which a test command fails.
- `steptrace ui` offers the same commands in a local web UI behind a login.
- `steptrace demo` creates a sample session with a planted bug to try it on.
