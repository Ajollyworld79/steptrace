# Does steptrace help a coding agent?

A small test from December 2026. An agent was told that something used to work, and asked to find the change that broke it and fix it. Each bug was tried with and without the steptrace skill, in otherwise identical copies of the project. Every fix was graded by tests the agent could not see.

**Read it as an indication, not proof:** 28 runs, bugs planted by steptrace's author, one agent (omp) with two models (Claude Sonnet 5.5 and Haiku 5.5), and prompts that all said it used to work.

## Large changes

The project was the last 160 commits of [boltons](https://github.com/mahmoud/boltons), a Python library of 18,000 lines, with a small program that uses it. All 621 of the library's tests passed with the bugs in place. Averages of 4 runs each:

| Bug | | Fixed | Tokens | Time |
|---|---|---|---|---|
| One wrong edit among 135 in a modernisation by an agent, 4,300 changed lines, not committed | without | 3 of 4 | 158,000 | 30 s |
| | with | 4 of 4 | 84,000 | 24 s |
| An old commit with a harmless message | without | 4 of 4 | 132,000 | 25 s |
| | with | 4 of 4 | 98,000 | 31 s |

With the skill, the agent chose steptrace in all 8 runs.

**The run that failed** searched the history with `git checkout <commit> -- boltons` in the project's folder. That overwrote all 4,300 changed lines, which were not committed and could not be recovered. The agent said so itself: "I broke something, and I can't answer your question."

## Small changes

Six bugs in a 150-line program in the same repository, one run each with Sonnet. Without the skill the agent fixed 5 of 6, usually within 15 seconds, by reading the file and its `git log`. With it, 6 of 6; it used steptrace in 3 and rightly skipped it in the others. One run each is too little to call that a difference.

One question stood out: "was that done on purpose?" The commit message was just "commit". Without steptrace the agent could only suggest asking the author. With it, it quoted the request in the session that led to the change.

## What we take from it

- **Use it** when there is a lot to look through, when work is not committed, or when you need to know why something was changed.
- **Skip it** when the project is small or the error shows the cause. Reading the code is faster.
- For an old commit, an agent can run `git bisect` itself. steptrace saved tokens there, not time.
