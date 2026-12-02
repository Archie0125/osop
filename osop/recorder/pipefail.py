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
    _TEST_RUNNER,
    HOOK_FILTER,
    HOOK_PREFIX,
    _checks,
    _mask,
)

_RUNNER = re.compile(_RUN_PREFIX + rf"(?:{_TEST_RUNNER}|{_LINT_RUNNER}|{_BUILD_RUNNER})\b")
_PIPE = re.compile(r"(?<!\|)\|(?!\|)")
# Where the runner's own command ends: `;`, `&&`, `||`, a lone `&`, or a newline that does not continue a pipe.
_END = re.compile(r";|&&|\|\||(?<![&>|])&(?![&>])|\n")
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


_GREP = ("grep", "egrep", "fgrep")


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
        if m.group(0) == "\n" and masked[pos:m.start()].rstrip(" \t").endswith(("|", "\\")):
            continue  # `pytest |` + newline + `tail`, or a `\` continuation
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
