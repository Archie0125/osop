"""`set -o pipefail;` in front of a command that pipes a test, lint or build runner.

`pytest 2>&1 | tail -20` exits with tail's status: a failing run looks like a success to the agent, and the
transcript keeps no exit status for the receipt. With pipefail the pipeline fails when the runner fails.
hooks/osop-pipefail.py applies this as a Claude Code PreToolUse hook.
"""

import re

from osop.recorder.receipt import (
    _BUILD_RUNNER,
    _HEREDOC,
    _LINT_RUNNER,
    _PIPEFAIL,
    _QUOTED,
    _RUN_PREFIX,
    _TEST_COMMAND,
    _TEST_RUNNER,
    HOOK_FILTER,
    HOOK_PREFIX,
    _checks,
    _mask,
)

_RUNNER = re.compile(_RUN_PREFIX + rf"(?:{_TEST_RUNNER}|{_LINT_RUNNER}|{_BUILD_RUNNER})\b")
_PIPE = re.compile(r"(?<!\|)\|(?!\|)")
# Where the runner's own command ends: `;`, `&&`, `||`, a lone `&`, or a newline that does not continue a pipe.
_END = re.compile(r";|&&|\|\||(?<![&>|<])&(?![&>])|\n")
_LEADING = re.compile(r"^[\s&]*(?:\d*>&?\d*\s*)*")  # `|& tail`
_GREP_STOPS = re.compile(r"(?:^|\s)-[A-Za-z]*[qlLm]|(?:^|\s)--(?:quiet|silent|max-count|files-with(?:out)?-match)")
_SED_QUITS = re.compile(r"(?<![A-Za-z_-])[qQ](?![A-Za-z_])")
_SCRIPT_EXITS = re.compile(r"\b(?:exit|last|break)\b")
# Tools that read everything, write it (or a count) on, and exit 0 whatever came in: safe in the middle of a
# pipeline. grep is not one, even with -v: it exits 1 when it lets nothing through.
_PASS_THROUGH = frozenset((
    "tail", "tee", "cat", "wc", "cut", "tr", "sort", "uniq", "sed", "gsed", "awk", "gawk", "mawk", "nawk",
    "column", "nl", "fold",
))


def with_pipefail(command: str, filter_grep: bool = False) -> str | None:
    """The command behind `set -o pipefail; `, or None when it should run as written.

    None when no runner is piped, when the command already sets or unsets pipefail (the agent is handling it),
    and when a runner is piped into a reader that stops before the end of its input (head, read, a shell
    loop, grep -q/-m/-l, sed … q, awk … exit): the runner then dies of a broken pipe (Python exits 120 on
    Windows, node with EPIPE), and pipefail would turn a passing run into a failed one. Also None when a
    segment before the last is anything but a known pass-through tool (tail, tee, cat, wc, cut, tr, sort,
    uniq, sed, awk, …): a filter in the middle exits 1 when nothing comes through (`ruff check . | grep -E
    'error|warning' | tail`, or a `grep -v` that drops the only line), and pipefail would fail that too.

    With filter_grep, a grep in the middle and a head in a runner's pipeline are called through a function defined
    in the prefix that turns their status into 0 and then reads what is left of the input: the runner's status
    decides, as the hook intends, grep's never did, and after head stops the runner still writes into an open
    pipe, so it runs to its end instead of dying of a broken pipe. Only a runner's pipeline: what feeds a head
    elsewhere (`yes`, `find /`) might never end. Claude Code's permission check cannot read a function
    definition: it asks (default mode) or denies (dontAsk) such a command, so the hook sets filter_grep only where
    nothing is asked (bypassPermissions, auto).
    """
    masked = _mask(command)
    if _PIPEFAIL.search(masked):
        return None
    # A runner the receipt would judge: not a version query, nor a helper script in tests/ (a server under timeout).
    if not any(_PIPE.search(masked, r.end(), _statement_end(masked, r.end()))
               for r in _RUNNER.finditer(masked) if _checks(masked, r)):
        return None
    # The prefix governs every pipeline in the command, not only the runner's, so every one must be safe.
    # A `case` pattern list (`rg | grep)`) splits like a pipe, and a word put into it breaks the command.
    filter_grep = filter_grep and not re.search(r"\bcase\b", masked) and not _misread(command, masked)
    filtered = []
    for start, end in _statements(masked):
        cuts = [pipe.end() for pipe in _PIPE.finditer(masked, start, end)]
        for i, (a, b) in enumerate(zip(cuts, cuts[1:] + [end], strict=False)):
            last = i == len(cuts) - 1
            lead = a + _LEADING.match(masked[a:b]).end()
            tool = _tool(masked[lead:b])
            grep = not last and tool in _GREP and not _stops_early(command[lead:b])
            head = tool == "head" and _runner_before(masked, start, a)
            if filter_grep and (grep or head):
                filtered.append(lead)
            elif _unsafe(masked[a:b], command[a:b], last=last):
                return None
    if not filtered:
        return f"set -o pipefail; {command}"
    for pos in reversed(filtered):
        command = f"{command[:pos]}{HOOK_FILTER} {command[pos:]}"
    return HOOK_PREFIX + command



# Printed after a test whose status a later command hides: the agent sees it, and the receipt reads it.
STATUS_LABEL = "osop: test exit="
_COMPOUND = re.compile(r"(?<![\w./-])(?:if|then|else|elif|fi|for|while|until|do|done|case|esac|select|function)"
                       r"(?![\w./-])")


def with_status_echo(command: str) -> str | None:
    """The command with `; echo "osop: test exit=$?"` right after its test, or None when it should run as written.

    `pytest -q; git status` exits with git's status: neither the agent nor the receipt learns the test's. The echo
    goes in when a `;` or a new line ends the test's statement and another command follows. Only for one test in the
    call, at the top level: no if, loop, case, function, brace group, open bracket or backquote anywhere around it,
    not behind `||`, not fed by a pipe, no heredoc in its statement, and the next command does not read `$?` or
    PIPESTATUS, which the echo would change. A test piped on is echoed through `${PIPESTATUS[0]}`, and only when
    with_pipefail makes that pipeline safe: a runner that head cuts off dies of a broken pipe, and that status says
    nothing about the tests; nor when a step gating the test is a pipe or a `!` (`ls | grep x && pytest | tail`),
    since when the gate fails PIPESTATUS is the gate's and can be 0. Shapes the mask may misread (an escaped quote,
    `$'…'`, a quote in a comment) and `--collect-only`, which runs no test, are left alone.

    After `cp a b && pytest` the status is the chain's: when cp fails the test never runs, and the line shows cp's
    status below cp's own error. The receipt counts such a status as the test's only when the output shows a test
    failure.
    """
    masked = _mask(command)
    tests = [m for m in _TEST_COMMAND.finditer(masked) if _checks(masked, m)]
    if (len(tests) != 1 or _COMPOUND.search(masked) or re.search(r"[{}]", re.sub(r"\$\{[^{}]*\}", "", masked))
            or _misread(command, masked) or _mask_unsure(command, masked)):
        return None
    test = tests[0]
    if masked[test.start()] == "\n" and masked[:test.start()].endswith("\\"):
        return None  # the runner's name is a word of the command the line continues: `printf '%s\n' \` + `pytest`
    start, end = next((s, e) for s, e in _statements(masked) if s < test.end() <= e)
    separator = _END.match(masked, end)
    if separator is None or separator.group(0) not in (";", "\n") or not masked[separator.end():].strip():
        return None
    # Before a comment, which the mask blanked; only what bash calls blank (U+3000 is part of a word to bash).
    pos = start + len(masked[start:end].rstrip(" \t\n"))
    if command[pos:pos + 1] in ('"', "'"):
        pos += 1  # the closing quote of a quoted runner (`"/venv/bin/pytest"`), which the mask turns into a space
    # Up to the runner's end: the match takes in a `(` right before it (`(pytest -q` + newline + `) && x`).
    if (not _balanced(masked[:test.end()]) or not _balanced(masked[test.end():pos]) or "<<" in masked[start:end]
            or masked[:start].rstrip().endswith("||") or _PIPE.search(masked, start, test.end())
            or _reads_status(command, masked, separator.end()) or masked[pos - 1] == "\\"
            # collecting runs no test; `'--collect-only'` is passed without its quotes
            or re.search(r"--collect-only|(?<!\S)--co(?!\S)", re.sub(r"[\"']", "", command[start:end]))):
        return None
    piped = _PIPE.search(masked, test.end(), end) is not None
    if piped:
        # `pytest | grep "-q" READY`: the shell passes -q, grep may close the pipe early, and PIPESTATUS is then the
        # runner's broken pipe. with_pipefail goes by the masked flags, as on main; the echo needs the quoted ones.
        cuts = [p.start() for p in _PIPE.finditer(masked, test.end(), end)] + [end]
        if any(_tool(_LEADING.sub("", masked[a + 1:b], count=1)) in _GREP and _QUOTED_STOP.search(command[a + 1:b])
               for a, b in zip(cuts, cuts[1:], strict=False)):
            return None
    gate = masked[_list_start(masked, start):start]
    if piped and (_PIPE.search(gate) or re.search(r"(?<![^\s;&|(])!(?=\s)", gate)):
        # `ls | grep x && pytest | tail`: when the gate fails the test never runs, and PIPESTATUS is the gate's
        # (0 for ls). The gate's own status after `$?` never reads as a pass; a pipe's or a `!`'s first stage can.
        return None
    status = "${PIPESTATUS[0]}" if piped else "$?"
    echoed = f'{command[:pos]}; echo "{STATUS_LABEL}{status}"{command[pos:]}'
    if piped and with_pipefail(echoed, filter_grep=True) is None:
        return None
    return echoed


def _list_start(masked: str, start: int) -> int:
    """Where the `&&`/`||` list holding the statement at start begins: after the last `;`, `&` or new line before
    it, a new line right after `&&` or `||` aside."""
    begin = 0
    for _, end in _statements(masked):
        separator = _END.match(masked, end)
        if end >= start or separator is None:
            break
        if separator.group(0) in (";", "&") or (separator.group(0) == "\n"
                                                and not masked[:end].rstrip().endswith(("&&", "||"))):
            begin = separator.end()
    return begin


def _reads_status(command: str, masked: str, pos: int) -> bool:
    """Whether the first command after pos that is not a blank line or a comment reads the last status: `$?`,
    `${?}`, PIPESTATUS, a bare `exit` or `return`, or a heredoc whose body the shell expands (`$?` in it)."""
    while True:
        end = _statement_end(masked, pos)
        separator = _END.match(masked, end)
        if masked[pos:end].strip() or separator is None:
            break
        pos = separator.end()
    # `'exit'`, `eval "exit"`: a quoted first word, which the shell runs with its quotes removed
    first = re.match(r"\s*(?:(?:eval|builtin|command)\s+)?(\S+)", masked[pos:end])
    word = re.sub(r"[\"']", "", command[pos + first.start(1):pos + first.end(1)]) if first else ""
    # `$_` is the last word of the command before, which the echo would become; an open bracket (`rc=(` + newline
    # + `"$?"`) goes on past the line.
    return bool(re.search(r"\$\?|\$\{#?\?|PIPESTATUS|pipestatus|\$_(?!\w)|\$\{_\}", command[pos:end])  # `${?:-0}`
                or not _balanced(masked[pos:end])
                or re.search(r"(?<![\w./-])(?:exit|return)(?![\w./-])", masked[pos:end])  # `(exit)`, `eval exit`
                or re.match(r"(?:exit|return)(?![\w./-])", word)
                or re.search(r"<<-?[ \t]*\w", masked[pos:end]))  # a quoted delimiter is masked: `<<"""""`


def _mask_unsure(command: str, masked: str) -> bool:
    """Shapes the mask may misread, so the echo could land in a string, a heredoc body or an expansion: `$'…'`,
    an escaped quote, `;` or `&` outside quotes, two heredocs on one line, a heredoc whose closing word is indented
    (bash takes only an unindented one), a comment with an odd number of quotes (`# don't`, read before the
    comment is), a separator inside `${…}`."""
    bodies = [h.span() for h in _HEREDOC.finditer(command)]  # a heredoc body is masked before quotes are read
    comments = [c.group(1) for c in re.finditer(r"(?m)(?:^|[ \t;&|(])#([^\n]*)", command)
                if not any(start <= c.start() < end for start, end in bodies)]
    # A carriage return: Git Bash drops it before a new line and Linux bash keeps it, so `\` + CRLF may or may not
    # go on to the next line.
    return bool("$'" in command or "\r" in command or re.search(r"\\[\"';&]", masked)
                or any(len(re.findall(r"(?<!<)<<(?!<)", line)) > 1 for line in command.splitlines())
                or any(h.group(0).rsplit("\n", 1)[-1][:1] in (" ", "\t") or command[h.end():].split("\n", 1)[0]
                       for h in _HEREDOC.finditer(command))  # `  EOF` or `EOF example` does not close it
                or any(text.count("'") % 2 or text.count('"') % 2 for text in comments)
                or re.search(r"\$\{[^{}]*[;&|\n][^{}]*\}", masked)
                or re.search(r"\$\{[^{}]*[\"'][^{}]*\}", command))  # quotes in `"${K:-"a; b"}"` fool the mask


_GREP = ("grep", "egrep", "fgrep")
# A whole quoted word that is a flag making grep stop early: `"-q"`, `'-m1'`, `"--quiet"`; not a pattern such as
# `"passed| -failed"`.
_QUOTED_STOP = re.compile(r"""(?<!\S)(["'])(?:-[A-Za-z]*[qlLm]\w*|--(?:quiet|silent|max-count|files-with)\S*)\1"""
                          r"(?!\S)")


def _misread(command: str, masked: str) -> bool:
    """Shapes whose strings the mask does not see, so a word inserted at a "pipe" could land in text (a heredoc
    body written to a file): a heredoc delimiter it does not know (`<<\\EOF`, `<<'E-O-F'`), an escaped `\\|`
    outside quotes, a double-quoted `$(…)` that holds quotes of its own."""
    if any(not _HEREDOC.match(command, m.start()) for m in re.finditer(r"(?<!<)<<(?!<)", command)):
        return True
    if "\\|" in masked:
        return True
    return any(s.startswith('"') and "$(" in s and s.count("(") > s.count(")") for s in _QUOTED.findall(command))


def _runner_before(masked: str, start: int, pos: int) -> bool:
    """Whether a runner earlier in the statement feeds the pipe segment at pos. Not when a bracket opens between
    them and is still open (`pytest $(git diff | head -1)`: head reads git's output) or one closes that opened
    before the runner (`echo $(pytest | tail -1) | head`), and the same for a backquote; a `$(…)` closed in
    between is fine."""
    # The match takes in the `;`, `&` or newline before the runner, which lies before the statement's start.
    return any(start < r.end() <= pos and _checks(masked, r) and _balanced(masked[r.end():pos])
               for r in _RUNNER.finditer(masked))


def _balanced(text: str) -> bool:
    if text.count("`") % 2:
        return False
    depth = 0
    for char in text:
        depth += {"(": 1, ")": -1}.get(char, 0)
        if depth < 0:
            return False
    return depth == 0


def _stops_early(raw_segment: str) -> bool:
    # Quotes removed: the shell passes `"-q"` as -q. A pattern that merely looks like a flag leaves the pipe alone.
    return bool(_GREP_STOPS.search(re.sub(r"[\"']", "", raw_segment)))


def _tool(body: str) -> str:
    words = body.split()
    return re.sub(r".*/", "", words[0]).rstrip(")") if words else ""


def _statement_end(masked: str, pos: int) -> int:
    for m in _END.finditer(masked, pos):
        before = masked[pos:m.start()]
        if m.group(0) == "\n" and (before.rstrip().endswith(("|", "|&"))
                                   or (len(before) - len(before.rstrip("\\"))) % 2):
            # `pytest |` (or `|&`) + newline + `tail`, also over blank and comment lines; or a `\` continuation
            # (`\\` is an escaped backslash, and `\ ` an escaped space: the line ends there).
            continue
        return m.start()
    return len(masked)


def _statements(masked: str) -> list[tuple[int, int]]:
    """(start, end) of each statement: text between separators, a continued pipe kept whole."""
    spans = []
    pos = 0
    while True:
        end = _statement_end(masked, pos)
        spans.append((pos, end))
        separator = _END.match(masked, end)
        if separator is None:
            return spans
        pos = separator.end()


def _unsafe(masked_segment: str, raw_segment: str, last: bool) -> bool:
    """Whether pipefail could fail a passing run because of this pipe segment.

    A segment before the last must be a tool that passes everything through and exits 0 whatever it reads;
    any segment may not close its input before the runner is done writing.
    """
    body = _LEADING.sub("", masked_segment, count=1)
    tool = _tool(body)
    if not last and tool not in _PASS_THROUGH:
        return True
    if tool in ("head", "read", "while", "until"):
        return True  # a loop's body is cut off at its `;`, so its `break` cannot be seen: every loop counts
    if tool in ("grep", "egrep", "fgrep", "rg", "ag"):
        return bool(_GREP_STOPS.search(body))
    if tool in ("sed", "gsed"):
        return bool(_SED_QUITS.search(raw_segment))  # the script is quoted, so the raw text is needed
    if tool in ("awk", "gawk", "mawk", "nawk", "perl"):
        return bool(_SCRIPT_EXITS.search(raw_segment))
    return False
