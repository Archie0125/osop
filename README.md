# OSOP CLI

**What an AI agent actually did — read from its transcript, not its own report.**

```bash
pip install git+https://github.com/Archie0125/osop.git@2f826ed0ef6a05febcbdd9fdfbf1cbd9b10d4e7c
```

> Not on PyPI yet. Do not install the unrelated package of the same name from PyPI. The command above pins this commit.

Agents say "done" and "tests pass". OSOP checks the Claude Code session
transcript instead: every command the agent ran, what came back, and
whether it failed. No cooperation from the agent, no LLM, zero tokens.

## Quick start

```bash
# ...run a Claude Code session, then:
osop log                      # → ~/.osop/receipts/<project>/<date>-session-<id>.receipt.md
osop log -d fix-auth-bug      # name the receipt
osop log --brief              # the same, plus a one-line summary (what a Stop hook shows)
osop log --stdout             # print the receipt instead of writing a file
```

Receipts live under `~/.osop/receipts/`, never in the repo the agent worked on.

## The receipt

`receipt.md` is one page per session, sub-agents included. Facts first, the full command table collapsed at the end:

- **Claims**: what the agent's final message says it did, checked against the transcript. Only claims the transcript can judge are looked for: tests pass, lint passes, build succeeds, committed, pushed, merged (English and 繁體中文). Each gets `✅ backed`, `❌ contradicted`, `⚠️ cannot tell` or `❓ no evidence`, with the command that decided it. Rules only, no model: a question, an instruction or a negated sentence is not a claim. A "tests pass" sentence that gives a count ("13/13", "245 passed") that the last test run did not print is `⚠️ cannot tell`: that run was about other tests. The runs that did print the count are named but never used, so a count only ever moves a verdict to ⚠️
- **Goal**: the first prompt you typed
- **Tests**: every test run and its result, read from the exit status the tool reported and the whole output. `🟡 probably passed` means the output shows tests passing and no failure, but a pipe, `;` or `&` after the test command hid its exit status (`pytest | tail` reports `tail`'s exit code). `⚠️ unclear` means the status was hidden and the output does not settle it
- **Files changed**: files edited with Edit / MultiEdit / Write, plus shell commands that may have changed files (`>`, `tee`, `sed -i`, `mv`…). An edit with no result recorded is not counted
- **Errors**: every tool call that failed
- **No result recorded**: calls that never got a result, or were started in the background and no completion notice has arrived yet, so there is nothing to judge. When the notice arrives, its exit status counts, and what the command printed is read from the output file Claude Code names in it (the transcript never holds it); the receipt says so, and says when that file could not be read (Claude Code deletes old ones after about a week)
- **Git**: every `git commit` / `push` / `merge` and `gh pr merge`, with its result: what backs a "committed and pushed"
- **Sub-agents**, **Commands**: who ran what; the complete command table sits in a collapsed block

## Pipefail hook (optional)

`hooks/osop-pipefail.py` is a PreToolUse hook. It rewrites a Bash command before it runs, so that the exit status the agent and the receipt see is the test's:

- **A runner piped into a filter.** `pytest 2>&1 | tail -20` exits with tail's status. The hook puts `set -o pipefail;` in front, so the pipeline fails when the runner fails. This covers test, lint and build runners.
- **A reader that stops early, or a grep in the middle.** A reader that can stop early (`head`, `grep -q`, …) could kill the runner with a broken pipe under pipefail. A grep in the middle exits 1 when nothing matches. Both kinds of pipeline stay as written. In bypassPermissions and auto mode there is one exception: a head after a runner, or a mid-pipe grep that reads all its input, is called through a function that ignores its own status and reads the rest of the input, so pipefail can still be added.
- **A test followed by another command.** `pytest -q; git status` exits with git's status. In bypassPermissions and auto mode the hook adds `echo "osop: test exit=$?"` right after the test, or `${PIPESTATUS[0]}` when the test is piped, and the receipt reads that line.
  - After `cd app && pytest`, the line holds the status of the whole `&&` list. When the only steps before the test are simple ones (`cd app`, `set -e`, `X=1`) and `cd:` appears nowhere in the output, the receipt counts a failing status as the test's. Otherwise it counts it only when the output shows a test failure.
  - A script that counts as a test only because it sits in a `test/` or `tests/` folder (`node tests/smoke.js`) is judged by the line only when the call's output also shows a test result.
  - The echo is added only for a single test at the top level of the command, and not where the next command reads `$?`.
  - It is skipped when `$SHELL` is zsh, which has no PIPESTATUS.

The hook reads the command as text, by rules and lists of known runners and readers; it does not parse it as bash does. Where its rules cannot tell that a change is safe, it leaves that change out, but an unusual command can still be misread. For example, a pipe that ends in a reader not on its list of readers that stop early (`pytest | true`, `pytest | (head -5)`) still gets pipefail, and a passing run can then exit 141. The hook is not installed for you, and the pinned install does not include `hooks/`. To set it up:
1. Take `hooks/osop-pipefail.py` from the repo.
2. Run it with a python that can import osop; with one that cannot, the hook does nothing.
3. Add it to `settings.json` under `hooks` → `PreToolUse` with matcher `Bash`, as the file's docstring shows.

## Stop hook (optional)

`hooks/osop-stop.py` writes the receipt when a Claude Code turn ends and shows the one-line summary, claims first: `OSOP · claims: 1 contradicted ❌ (tests pass) · tests: last ❌ failed (3 runs, 1 failed) · … · receipt: …`. It checks the final message Claude Code hands the hook (`last_assistant_message`), so a transcript file that has not caught up yet does not matter. It is not installed for you: add it to `settings.json` under `hooks` → `Stop` with a python that has osop installed (see the file's docstring). Transcripts over 200 MB are skipped, and the summary says so (`OSOP_MAX_TRANSCRIPT_MB` changes the limit). Every Stop also appends the summary and the receipt's claim rows to `~/.osop/brief.log` (`OSOP_BRIEF_LOG` changes the path): the receipt is rewritten at each Stop, so this log is where you look back at what earlier turns claimed and how each claim was judged.

## Commands

| Command | What |
|---------|------|
| `osop log [session-id \| path]` | Write `receipt.md` from a Claude Code transcript (latest session for the current directory by default). `--brief` adds the one-line summary; `--last-message FILE` (or `-` for stdin) checks that text instead of the transcript's last assistant text |
| `osop init` | Add an OSOP section to the project's CLAUDE.md |

## What's next

Fewer ⚠️ verdicts on real runs. No parsers for other agents' transcripts are planned.

## License

Apache License 2.0
