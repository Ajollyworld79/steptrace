# Security

steptrace runs on your machine, reads your coding agents' session logs (which contain your code and often credentials), and can run a test command you choose in rebuilt copies of your repositories. Reports of anything that weakens that are very welcome.

## Reporting a vulnerability

Please report it privately through GitHub: the repository's **Security** tab, then **Report a vulnerability**. Do not open a public issue. Include the steptrace version (`steptrace version`), your OS, and steps to reproduce; a crafted session log is the most useful proof. You can expect a first answer within a week.

Only the latest release is supported; fixes are not backported.

## What steptrace is designed to protect against

- **Other websites in your browser.** The web UI only answers requests whose `Host` is its own address (against DNS rebinding) and, for anything that changes state, whose `Origin` is its own page (against cross-site requests). Its login cookie is `HttpOnly` and `SameSite=Strict`.
- **Other people reaching the UI.** It listens on 127.0.0.1 and only answers browsers that have logged in, with a one-time link or a password. Serving it beyond the machine (`--host`) requires a password, and repeated wrong passwords slow down and lock logins. Logging out, changing the password or deleting `~/.steptrace/ui-token` revokes logins.
- **Other users on the same machine.** Everything steptrace stores (caches, rebuilt file contents, clones, login secrets) is in `~/.steptrace`, readable by you only.
- **Crafted session logs.** Logs are treated as untrusted input: file paths in them cannot make a rebuild write outside the clone it works in, and commands found in them are only suggested as test commands when they are plain commands without shell expansion or redirection.
- **Leaking secrets when sharing output.** Everything steptrace shows (terminal, `--json`, web UI, error messages) has known credential formats masked. Masking is best effort: check output before you share it. `steptrace doctor --json` contains no titles, paths or content.

## What it does not protect against

- **The command you run.** `bisect --test` and `--setup` run the command you give them, as you, in a clone of your repository. A suggested command is still your choice: read it before you press **Bisect**.
- **The repository's own code.** Running a test runs the repository's code, as rebuilt from the session. If the agent wrote harmful code, the test can run it; run bisect on sessions you would also run the tests of.
- **Someone who can already act as you** on your machine, or read your files.
- **Plain HTTP beyond your machine.** With `--host`, use an SSH tunnel or a proxy with TLS.
