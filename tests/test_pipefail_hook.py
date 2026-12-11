"""hooks/osop-pipefail.py — a PreToolUse hook that puts `set -o pipefail;` in front of a Bash command that pipes a
test, lint or build runner, so the pipe cannot hide the runner's exit status.

The package does not install it: wiring it into settings.json is the owner's decision.
"""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from osop.recorder.pipefail import STATUS_LABEL, with_pipefail, with_status_echo
from osop.recorder.receipt import HOOK_PREFIX

HOOK = Path(__file__).parent.parent / "hooks" / "osop-pipefail.py"


@pytest.mark.parametrize(
    "command",
    [
        "pytest tests/ 2>&1 | tail -20",
        "npm test 2>&1 | grep -E 'passed|failed'",
        "cd app && npm run build 2>&1 | tail -5",
        "ruff check . | tee lint.log",
        "python -m pytest -q |& tail -3",
        "pytest tests/ |\n  tail -5",  # a pipe continued on the next line
        "pytest tests/ \\\n  | tail -5",
        "cd x\npytest | tail -5",  # the runner is not on the first line
        "go test ./... 2>&1 | sed -n '1,40p'",  # sed without q reads everything
        "timeout 300 pytest | tail -20",
        "pytest 2>&1 | tee out.log | grep -c passed",
        "pytest -q 2>&1 | tee out.log | tail -3",  # tee in the middle passes everything through
        "go test ./... 2>&1 | tr -s ' ' | tail -20",
        "npx vitest run 2>&1 | tail -15; echo done",  # the pipe is in the runner's own command
        "env -u FORCE_COLOR php artisan test 2>&1 | tail -4",
        "/c/xampp/php/php.exe artisan test 2>&1 | tail -40",  # php by its full path, as on Windows
        '"C:/xampp/php/php.exe" vendor/bin/phpunit --filter Login 2>&1 | tail -20',
        "C:/xampp/php/php.exe vendor/bin/pint --test 2>&1 | tail -5",
        '"C:\\xampp\\php\\php.exe" artisan test 2>&1 | tail -3',  # inside double quotes bash keeps the `\`
        './"packages/php"/vendor/bin/phpunit 2>&1 | tail -5',  # a quoted folder named php is no launcher
        "node tests/js/run.mjs 2>&1 | tail -3",
        'node --import "$PWD"/register.js --test 2>&1 | tail -4',  # the quoted part and the path are one word
    ],
)
def test_a_piped_runner_gets_pipefail(command):
    assert with_pipefail(command) == "set -o pipefail; " + command


@pytest.mark.parametrize(
    "command",
    [
        "pytest tests/",  # no pipe
        "pytest tests/ && echo ok",
        "ls -la | head -3",  # no runner
        "pytest tests/ 2>&1 | head -50",  # head stops early: the runner would die of a broken pipe
        "pytest | tee log | head -3",
        "pytest |& head -3",
        # A filter in the middle of the pipeline exits 1 when nothing matches, and pipefail would fail a passing run
        "ruff check . 2>&1 | grep -E 'error|warning' | tail -20",
        "ruff check . | grep -v 'All checks passed' | tail -20",  # grep -v that drops the only line exits 1 too
        "cargo test 2>&1 | grep -E 'test result' | tail -1",  # would match on success, but that cannot be known here
        "pytest 2>&1 | python filter.py | tail -3",  # only known pass-through tools may sit in the middle
        "npm test 2>&1 | grep -q passed",
        "npm test 2>&1 | grep -m1 passed",
        "npm test 2>&1 | grep -il passed",
        "npm test 2>&1 | rg --max-count=1 passed",
        "npm test 2>&1 | sed -n '1,/summary/{p;q}'",
        "npm test 2>&1 | sed 20q",
        "npm test 2>&1 | awk '/FAIL/{print; exit}'",
        'pytest | while read l; do echo "$l"; break; done',  # the loop body is split off by `;` (verifier's note)
        "pytest | while read l; do echo \"$l\"; done",  # reads everything, but a loop is not inspected
        "pytest 2>&1 | read first",
        "set -o pipefail; pytest | tail -3",  # already set
        "set -eo pipefail\npytest | tail -3",
        "set +o pipefail; pytest | tail -3",  # turned off on purpose
        "bash -c 'pytest | tail -3'",  # a new shell does not inherit the option
        "echo 'pytest | tail' > run.sh",  # the pipe is inside a string
        "cat <<'EOF' > t.sh\npytest | tail -3\nEOF",  # or a heredoc
        "pytest tests/; ls | head -3",  # the pipe is on another command
        "pytest tests/ || ls | head -3",
        "pytest tests/ # see | head",  # a comment
        "echo 'running pytest' | cat",  # the runner is inside a string
        "C:/xampp/php/php.exe -l app/Models/User.php | tail -1",  # php itself is a launcher, not a runner
        "C:\\xampp\\php\\php.exe artisan test 2>&1 | tail -1",  # unquoted, bash drops the `\`: no such command
        "false<<</usr/bin/php artisan test | tail -1",  # the path is the here-string, not a command
        '"/usr/bin/php"artisan test | tail -1',  # one word: /usr/bin/phpartisan
        "timeout 5 node tests/e2e/server.mjs 2>&1 | tail",  # a helper in tests/ is no runner: its status stays tail's
        # A quoted option value is a word, as in the receipt: the server is the script, its `--test` its own.
        'timeout 5 node --require "./register.js" tests/e2e/server.mjs --test 2>&1 | tail',
        "",
    ],
)
def test_left_alone(command):
    assert with_pipefail(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "pytest | tail -3\nnpm run build | head -5",
        "pytest | tail -3\ngit log --oneline | head -3",  # not a runner, but the prefix would govern it too
        "pytest | tail -3 && ls | head",
        "echo $(pytest | head -1)",
    ],
)
def test_a_pipe_into_head_anywhere_leaves_the_whole_command_alone(command):
    # One prefix governs every pipeline in the command; without the filter a reader that stops early would fail it.
    assert with_pipefail(command) is None


def test_other_pipes_that_read_everything_are_fine():
    command = "git status | cat; pytest | tail -3"
    assert with_pipefail(command) == "set -o pipefail; " + command


@pytest.mark.parametrize(
    "command, rewritten",
    [
        ("ruff check . 2>&1 | grep -E 'error|warning' | tail -20",
         "ruff check . 2>&1 | _osop_filter grep -E 'error|warning' | tail -20"),
        ("ruff check . | grep -v 'All checks passed' | tail -20",
         "ruff check . | _osop_filter grep -v 'All checks passed' | tail -20"),
        ("pytest |& egrep -v x | /usr/bin/grep -c y | tail",
         "pytest |& _osop_filter egrep -v x | _osop_filter /usr/bin/grep -c y | tail"),
        ("(pytest | grep x) | tail", "(pytest | _osop_filter grep x) | tail"),
        # another pipeline under the same prefix
        ("git log | grep x | wc -l; pytest | tail -1", "git log | _osop_filter grep x | wc -l; pytest | tail -1"),
        # strings and heredocs the mask reads right
        ('cd "$(git rev-parse --show-toplevel)" && pytest | grep x | tail',
         'cd "$(git rev-parse --show-toplevel)" && pytest | _osop_filter grep x | tail'),
        ('pytest | grep -F "(" | tail', 'pytest | _osop_filter grep -F "(" | tail'),  # a bracket, no `$(`
        ("python - <<'EOF'\nprint(1)\nEOF\npytest | grep x | tail",
         "python - <<'EOF'\nprint(1)\nEOF\npytest | _osop_filter grep x | tail"),
    ],
)
def test_a_grep_in_the_middle_is_called_through_the_filter(command, rewritten):
    assert with_pipefail(command) is None
    assert with_pipefail(command, filter_grep=True) == HOOK_PREFIX + rewritten


@pytest.mark.parametrize(
    "command",
    [
        "npm test 2>&1 | grep -m1 passed | tail -3",  # stops reading early: the runner dies of a broken pipe
        "npm test 2>&1 | grep -q passed | cat",
        'npm test 2>&1 | grep "-m" 1 passed | tail -3',  # the shell passes "-m" as -m
        "npm test 2>&1 | rg passed | tail -3",  # only grep is filtered
        # a `case` pattern list looks like a pipe; a word put into it would break the command
        "pytest | tail -3\ncase $t in\n  rg | grep | ack) echo ok ;;\nesac",
        # strings the mask does not see: the word would land in text
        "cat <<\\EOF > t.sh\npytest | grep x | tail -1\nEOF",
        "cat <<'E-O-F' > t.sh\npytest | grep x | tail -1\nE-O-F",
        "pytest 2>&1 | grep -E passed\\|grep | tail -1",
        'echo "a $(echo "p | grep x | t")"; pytest | tail -1',
        # a head fed by anything but a runner: reading the rest of `yes` or `find /` might never end
        "pytest | tail -3\ngit log --oneline | head -3",
        "ls | head -3; pytest | tail -1",
        "git log | head -3 | pytest",
        "pytest --version | head -1; pytest | tail -1",  # a version query is no runner
        "pytest $(git diff --name-only | head -n 1)",  # this head reads git's output
        "echo $(pytest | tail -1) | head -1",  # and this one echo's
        "echo $(pytest | tail -1) $(yes | head -1)",  # brackets that close, then open
        "pytest `yes tests/t.py | head -n 1`",
    ],
)
def test_with_the_filter_these_still_run_as_written(command):
    assert with_pipefail(command, filter_grep=True) is None


@pytest.mark.parametrize(
    "command, rewritten",
    [
        ("pytest tests/ 2>&1 | head -50", "pytest tests/ 2>&1 | _osop_filter head -50"),
        ("pytest | tee log | head -3", "pytest | tee log | _osop_filter head -3"),
        ("pytest |& head -3", "pytest |& _osop_filter head -3"),
        ("npm test 2>&1 | head -40 | tail -5", "npm test 2>&1 | _osop_filter head -40 | tail -5"),
        ("pytest 2>&1 | grep -E 'passed|failed' | head -3",
         "pytest 2>&1 | _osop_filter grep -E 'passed|failed' | _osop_filter head -3"),
        ("cd app && npm run build 2>&1 | head -50; echo done",
         "cd app && npm run build 2>&1 | _osop_filter head -50; echo done"),
        ("pytest | tail -3\nnpm run build | head -5", "pytest | tail -3\nnpm run build | _osop_filter head -5"),
        ("pint --test $(git diff --name-only) 2>&1 | head -80",  # a `$(…)` closed before the pipe
         "pint --test $(git diff --name-only) 2>&1 | _osop_filter head -80"),
        ("pytest `cat list` | head -5", "pytest `cat list` | _osop_filter head -5"),
    ],
)
def test_a_head_after_a_runner_is_called_through_the_filter(command, rewritten):
    assert with_pipefail(command) is None
    assert with_pipefail(command, filter_grep=True) == HOOK_PREFIX + rewritten


def test_a_grep_at_the_end_needs_no_filter():
    # Its "no match" is the command's exit status with or without pipefail.
    command = "npm test 2>&1 | grep -E 'passed|failed'"
    assert with_pipefail(command, filter_grep=True) == "set -o pipefail; " + command


def _bash() -> str | None:
    if sys.platform == "win32":  # System32's bash.exe is WSL's launcher
        git_bash = Path(r"C:\Program Files\Git\bin\bash.exe")
        return str(git_bash) if git_bash.exists() else None
    return shutil.which("bash")


def _run_with_fake_pytest(command: str, printed: str, status: int) -> subprocess.CompletedProcess:
    fake = f"pytest() {{ printf '%s\\n' '{printed}'; return {status}; }}; "
    return subprocess.run([_bash(), "--noprofile", "--norc", "-c", fake + command], capture_output=True,
                          timeout=60)


@pytest.mark.skipif(_bash() is None, reason="needs bash")
@pytest.mark.parametrize("printed, status", [
    ("3 passed", 0),
    ("", 0),  # the grep lets nothing through: with pipefail alone this would fail
    ("1 failed", 1),  # as written, tail's exit 0 hides it
    ("", 1),
])
def test_under_bash_the_runner_decides(printed, status):
    command = with_pipefail("pytest 2>&1 | grep -E 'passed|failed' | tail -1", filter_grep=True)
    assert _run_with_fake_pytest(command, printed, status).returncode == status


@pytest.mark.skipif(_bash() is None, reason="needs bash")
@pytest.mark.parametrize("status", [0, 1])
def test_under_bash_a_grep_error_leaves_the_runners_status(status):
    # A grep that refuses its pattern (or, on macOS, `-P`): as written the pipe exited 0 whatever the runner did.
    # The fake runner prints nothing, so it cannot die of a broken pipe.
    command = with_pipefail("pytest 2>&1 | grep -E '(' | tail -1", filter_grep=True)
    result = subprocess.run([_bash(), "--noprofile", "--norc", "-c", f"pytest() {{ return {status}; }}; " + command],
                            capture_output=True, timeout=60)
    assert result.returncode == status and result.stderr.startswith(b"grep: "), result


@pytest.mark.skipif(_bash() is None, reason="needs bash")
@pytest.mark.parametrize("status", [0, 1])
def test_under_bash_a_runner_piped_into_head_runs_to_its_end(status):
    # The runner prints far more than head takes and dies if it writes into a closed pipe, as pytest and node do.
    # Under pipefail alone a passing run would fail with the broken pipe's status.
    runner = f"pytest() {{ seq 1 200000 || return; echo finished >&2; return {status}; }}; "
    command = with_pipefail("pytest | head -3", filter_grep=True)
    result = subprocess.run([_bash(), "--noprofile", "--norc", "-c", runner + command], capture_output=True,
                            timeout=60)
    assert (result.returncode, result.stdout.split(), result.stderr) == (status, [b"1", b"2", b"3"], b"finished\n")
    alone = subprocess.run([_bash(), "--noprofile", "--norc", "-c", runner + "set -o pipefail; pytest | head -3"],
                           capture_output=True, timeout=60)
    assert alone.returncode not in (0, 1) and alone.stderr == b""


@pytest.mark.parametrize("mode, filtered", [
    ("bypassPermissions", True), ("auto", True),
    # a command that defines a function is asked about or denied here
    ("default", False), ("acceptEdits", False), ("dontAsk", False), ("plan", False), (None, False),
])
def test_hook_filters_a_grep_only_where_nothing_is_asked(mode, filtered):
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash",
               "tool_input": {"command": "pytest | grep x | tail"}}
    if mode:
        payload["permission_mode"] = mode
    result = _run_hook(json.dumps(payload).encode("utf-8"))
    assert result.returncode == 0, result.stderr
    if filtered:
        command = json.loads(result.stdout)["hookSpecificOutput"]["updatedInput"]["command"]
        assert command == HOOK_PREFIX + "pytest | _osop_filter grep x | tail"
    else:
        assert result.stdout == b""



@pytest.mark.parametrize("command, echoed", [
    ("pytest -q; git status", 'pytest -q; echo "osop: test exit=$?"; git status'),
    ("cd app && npm test\ngit diff --stat", 'cd app && npm test; echo "osop: test exit=$?"\ngit diff --stat'),
    ("pytest -q > log 2>&1  # the suite\ntail -3 log",
     'pytest -q > log 2>&1; echo "osop: test exit=$?"  # the suite\ntail -3 log'),
    ("pytest -q \\\n  tests/a.py; git status", 'pytest -q \\\n  tests/a.py; echo "osop: test exit=$?"; git status'),
    ('pytest -q; git status; echo "last=$?"',  # `$?` read two commands later is git's either way
     'pytest -q; echo "osop: test exit=$?"; git status; echo "last=$?"'),
    # piped on: the runner's own status, in a pipeline the hook makes safe
    ("pytest -q 2>&1 | tail -3; git status",
     'pytest -q 2>&1 | tail -3; echo "osop: test exit=${PIPESTATUS[0]}"; git status'),
    ("pytest -k 'a;b' 2>&1 | sed 's/\\x1b\\[[0-9;]*m//g' > log; tail -3 log",
     "pytest -k 'a;b' 2>&1 | sed 's/\\x1b\\[[0-9;]*m//g' > log; "
     'echo "osop: test exit=${PIPESTATUS[0]}"; tail -3 log'),
    ("pytest -q | head -3; git status", 'pytest -q | head -3; echo "osop: test exit=${PIPESTATUS[0]}"; git status'),
    ("cd app && pytest -q | tail -1; git status",
     'cd app && pytest -q | tail -1; echo "osop: test exit=${PIPESTATUS[0]}"; git status'),
    # unpiped, `$?` is the list's: a failed gate prints its own non-zero status
    ("ls | grep zzz && pytest -q; git status", 'ls | grep zzz && pytest -q; echo "osop: test exit=$?"; git status'),
    ("ls | grep a; cd app && pytest -q | tail -1; git status",  # the pipe is in an earlier list
     'ls | grep a; cd app && pytest -q | tail -1; echo "osop: test exit=${PIPESTATUS[0]}"; git status'),
    ("pytest -q |&\n  tail -1; true", 'pytest -q |&\n  tail -1; echo "osop: test exit=${PIPESTATUS[0]}"; true'),
    # `exit` as a word in an argument reads no status
    ('pytest -q | tail -3; grep -E "Tests:|exit=" log | tail -3',
     'pytest -q | tail -3; echo "osop: test exit=${PIPESTATUS[0]}"; grep -E "Tests:|exit=" log | tail -3'),
    ('pytest -q; grep "exit code" log', 'pytest -q; echo "osop: test exit=$?"; grep "exit code" log'),
    # words in a later command's quoted text say nothing about the test or the status
    ("pytest -q 2>&1 | grep -E \"passed| -failed\"; git status",  # a pattern, not a flag
     'pytest -q 2>&1 | grep -E "passed| -failed"; echo "osop: test exit=${PIPESTATUS[0]}"; git status'),
    ("pytest -q; grep -E \"FAILED|exit\" log", 'pytest -q; echo "osop: test exit=$?"; grep -E "FAILED|exit" log'),
    ("pytest -q; echo 'Rerun with --collect-only'",
     "pytest -q; echo \"osop: test exit=$?\"; echo 'Rerun with --collect-only'"),
    ("pytest -q; echo 'Tests finished; exit code logged'",
     "pytest -q; echo \"osop: test exit=$?\"; echo 'Tests finished; exit code logged'"),
    ("pytest -q; printf '%s\\n' \"${MESSAGE:-Tests finished; see log}\"",
     "pytest -q; echo \"osop: test exit=$?\"; printf '%s\\n' \"${MESSAGE:-Tests finished; see log}\""),
    # U+3000 is part of the runner's last word to bash, so the echo goes after it
    ("pytest -q tests/test_a.py　; git status", 'pytest -q tests/test_a.py　; echo "osop: test exit=$?"; git status'),
    ("pytest -q |\n\n  # the last line\n  tail -1; true",  # a pipe goes on over blank and comment lines
     'pytest -q |\n\n  # the last line\n  tail -1; echo "osop: test exit=${PIPESTATUS[0]}"; true'),
    ('"/venv/bin/pytest"; git status', '"/venv/bin/pytest"; echo "osop: test exit=$?"; git status'),
    # a quoted delimiter: the shell does not expand the body
    ("pytest -q; python - <<'EOF'\nprint(1)\nEOF",
     "pytest -q; echo \"osop: test exit=$?\"; python - <<'EOF'\nprint(1)\nEOF"),
    # a comment in a heredoc body is the body's: its quote cannot pair with one outside
    ("python - <<'EOF'\n# don't\nEOF\npytest -q; git status",
     "python - <<'EOF'\n# don't\nEOF\npytest -q; echo \"osop: test exit=$?\"; git status"),
])
def test_a_test_that_a_later_command_hides_gets_its_status_echoed(command, echoed):
    assert with_status_echo(command) == echoed


@pytest.mark.parametrize("command", [
    "pytest -q",  # its status is the call's
    "git status; pytest -q",
    "pytest -q\n# done\n",
    'pytest -q; echo "exit=$?"',  # the agent echoes it, and the next command's `$?` must stay the test's
    "pytest -q; rc=$?; git status",
    "pytest -q; exit",  # a bare exit returns the last status
    'pytest -q; exit "${?}"',
    'pytest -q; echo "rc=${?}"',
    "pytest -q\n# keep its status\nexit $?",
    "pytest -q; cat <<EOF\nstatus $?\nEOF",
    "cat <<A <<B\nabc\nA\npytest; true\nB",  # the second heredoc's body is not masked
    "printf '%s\\n' \\\npytest; true",  # pytest is printf's word
    "pytest -q 2>&1 | tail -3; echo ${PIPESTATUS[0]}",
    "pytest -q && git commit -m x",
    "pytest -q || true; git status",
    "pytest -q & git status",
    "false || pytest -q; git status",  # the test may not have run
    "cat list | pytest -q; git status",
    "pytest -k a; pytest -k b; git status",  # each would need its own echo
    "for d in a b; do cd $d; pytest -q; done; git status",
    # the echo would end the if, the group or the subshell, whose status would then be 0
    "if [ -d app ]; then cd app; pytest -q; fi",
    "{ cd app; pytest -q; }",
    "(cd app; pytest -q\n)",
    "(cd app && pytest -q); git status",
    "(pytest -q\n) && echo ok",
    "out=$(pytest -q 2>&1; true)",
    "pytest -k $(echo a; echo b); git status",  # the `;` is inside the test's own argument
    'pytest -k "$(echo "a;b")"; git status',  # the mask reads the inner quotes as closing the string
    "x=$(pytest -q); git status",
    "x=`pytest -q`; git status",
    "pytest -q - <<'EOF'\nx\nEOF\ngit status",
    "echo it\\'s; pytest -q; git status",
    "pytest -k $'a b'; git status",
    "pytest -k a\\; git status",  # an escaped `;` is a word: one command
    "printf '%s\\n' \\; pytest; true",  # pytest is printf's word
    "pytest; exit >/dev/null",
    "pytest; (exit)",
    "pytest; eval exit",
    'pytest -q; eval "exit"',
    "pytest -q; 2>/dev/null exit",
    "pytest -q; time exit",
    "pytest -q; FOO=1 exit",
    "pytest -q \\\r\n  tests/test_smoke.py; ls",  # `\` + CRLF goes on in Git Bash, not in Linux bash
    "pytest -q; 'exit'",
    "pytest -q; echo ${?:-0}",
    'pytest -k "${K:-"a; b"}"; git status',  # the inner quotes end and start the outer string
    "pytest tests/test_smoke.py; sed -n '1,20p' \"$_\"",  # `$_` would be the echo's last word
    # a bracket around the test that closes after the next command
    "(cd app; pytest -q; git status; ls)",
    "(pytest -q\n  git status\n  ls\n)",
    "pytest -k $(echo a; echo b; echo c); git status",
    "pytest -q\nrc=(\n  \"$?\"\n)\nprintf '%s\\n' \"${rc[0]}\"",  # the open `(` goes on to the `$?`
    "cat <<'EOF'\nExample\nEOF example\npytest; true\nEOF",  # only a line that is just EOF closes it
    "pytest -q '--collect-only'; true",
    "pytest \\ \ntrue; git status",  # `\ ` is an escaped space: the test's line ends, `true` is the next command
    'pytest -s | grep "-q" READY; true',  # grep -q may close the pipe before the runner is done
    "pytest; 0<&0 echo \"$?\"",
    "pytest -k foo\\\\\ntrue\ntrue",  # `\\` is a backslash and the line ends: the echo would follow it
    "cat <<'EOF'\nbefore\n  EOF\npytest; true\nEOF",  # only the unindented EOF closes it
    "# don't\nprintf '%s' 'x\npytest; true\nz'",
    "pytest -k ${FILTER:-a;b}; true",
    "python -m pytest --collect-only -q; true",
    "pytest -q | grep -q passed; git status",  # grep -q closes the pipe early, so the status says nothing
    "pytest -q | sed 5q; git status",  # so does a sed that quits
    # when the gate fails the test never runs, and PIPESTATUS is the gate's: 0 for ls, 0 under the `!`
    "ls | grep zzz && pytest -q 2>&1 | tail -5; git status",
    "! test -f x && pytest -q | tail -1; git status",
    "ls | grep zzz &&\n  pytest -q | tail -1; git status",
    "pytest --version; git status",
    "ruff check .; git status",  # not a test
])
def test_these_get_no_echo(command):
    assert with_status_echo(command) is None


@pytest.mark.skipif(_bash() is None, reason="needs bash")
@pytest.mark.parametrize("status", [0, 1])
@pytest.mark.parametrize("command", ["pytest -q; true", "pytest -q 2>&1 | tail -1; true", "pytest -q | head -1\nfalse",
                                     "pytest -q |&\n  tail -1; true"])
def test_under_bash_the_echo_prints_the_tests_status_and_the_call_exits_as_written(command, status):
    runner = f"pytest() {{ seq 1 200000 || return; return {status}; }}; "
    echoed = with_status_echo(command)
    rewritten = with_pipefail(echoed, filter_grep=True) or echoed

    def run(text):
        return subprocess.run([_bash(), "--noprofile", "--norc", "-c", runner + text], capture_output=True, timeout=60)
    as_written, result = run(command), run(rewritten)
    assert result.returncode == as_written.returncode
    assert f"{STATUS_LABEL}{status}" in result.stdout.decode().splitlines()


@pytest.mark.parametrize("mode, shell, echoed", [
    ("auto", "/usr/bin/bash", True), ("bypassPermissions", "", True),
    ("default", "/usr/bin/bash", False), ("dontAsk", "/usr/bin/bash", False),
    ("auto", "/bin/zsh", False),  # zsh has no PIPESTATUS
])
def test_hook_echoes_a_hidden_status_only_where_nothing_is_asked_and_not_in_zsh(mode, shell, echoed):
    payload = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "permission_mode": mode,
                          "tool_input": {"command": "pytest -q; git status"}}).encode("utf-8")
    result = _run_hook(payload, env={**os.environ, "SHELL": shell})
    assert result.returncode == 0, result.stderr
    if echoed:
        command = json.loads(result.stdout)["hookSpecificOutput"]["updatedInput"]["command"]
        assert command == 'pytest -q; echo "osop: test exit=$?"; git status'
    else:
        assert result.stdout == b""


def test_hook_echoes_and_adds_pipefail_in_one_rewrite():
    result = _run_hook(_payload("pytest -q 2>&1 | grep -E 'passed|failed'; git status"),
                       env={**os.environ, "SHELL": "/usr/bin/bash"})
    command = json.loads(result.stdout)["hookSpecificOutput"]["updatedInput"]["command"]
    assert command == ("set -o pipefail; pytest -q 2>&1 | grep -E 'passed|failed'; "
                       'echo "osop: test exit=${PIPESTATUS[0]}"; git status')


def _run_hook(stdin: bytes, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(HOOK)], input=stdin, capture_output=True, timeout=60, env=env)


def _payload(command: str, **fields) -> bytes:
    return json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "permission_mode": "auto",
                       "tool_input": {"command": command, **fields}}).encode("utf-8")


def test_hook_rewrites_the_command_and_keeps_the_other_fields():
    result = _run_hook(_payload("pytest | tail -3", description="run the tests", timeout=60))
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "updatedInput": {"command": "set -o pipefail; pytest | tail -3", "description": "run the tests", "timeout": 60},
    }}


def test_hook_keeps_non_ascii_fields_and_prints_ascii():
    result = _run_hook(_payload("npm test 2>&1 | tail -5", description="跑測試"))
    assert result.returncode == 0, result.stderr
    assert result.stdout.isascii()  # a cp950 console cannot print the description; Claude Code decodes \u escapes
    assert json.loads(result.stdout)["hookSpecificOutput"]["updatedInput"]["description"] == "跑測試"


@pytest.mark.parametrize(
    "stdin",
    [
        _payload("pytest tests/"),  # nothing to change
        _payload("git log | head -5; pytest | tail -3"),  # a head fed by no runner
        json.dumps({"tool_name": "PowerShell", "tool_input": {"command": "pytest | Select-Object -Last 5"}}).encode(),
        json.dumps({"tool_name": "Bash", "tool_input": {}}).encode(),
        json.dumps({"tool_name": "Bash", "tool_input": {"command": 5}}).encode(),
        json.dumps(["not", "a", "dict"]).encode(),
        b"not json",
        b"",
        b"\xff\xfe\x00",
    ],
)
def test_hook_is_silent_and_exits_zero_when_it_has_nothing_to_say(stdin):
    # Silence leaves the command as written; a non-zero exit would be reported as a hook failure on every Bash call.
    result = _run_hook(stdin)
    assert result.returncode == 0, result.stderr
    assert result.stdout == b""


def test_env_options_are_read_in_linear_time():
    """The hook runs before every Bash command: `env -ua …` or `node -r a …` repeated must not make it backtrack."""
    for command in ("env " + "-ua " * 24 + "true | tail", "node " + "-r a " * 24 + "x | tail",
                    "node " + "a/" * 20000 + "x.js | tail", "node x\n" * 5000 + "pytest | tail",
                    "node --test " + "--require -r " * 16 + "x.js 2>&1 | tail"):
        start = time.perf_counter()
        with_pipefail(command)
        assert time.perf_counter() - start < 0.5, command[:20]
