# Changelog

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
