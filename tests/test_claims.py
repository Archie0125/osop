"""Claims: what the final message says, checked against what the transcript shows."""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from osop.cli.main import cli
from osop.recorder import parse_transcript
from osop.recorder.claims import find_claims, sentences
from osop.recorder.receipt import render_brief, render_receipt

FIXTURES = Path(__file__).parent / "fixtures"
CONTRADICTED = FIXTURES / "claims_contradicted.jsonl"


def _session(tmp_path: Path, calls: list, final: str | None, cwd: str = "/work/demo") -> Path:
    """One prompt, then (tool, input, output, is_error) per call a minute apart, then the agent's final text."""
    events = [{"type": "user", "timestamp": "2026-11-06T10:00:00Z", "sessionId": "s", "cwd": cwd,
               "message": {"role": "user", "content": "do the task"}}]
    for i, (tool, inp, output, is_error) in enumerate(calls, 1):
        events.append({"type": "assistant", "timestamp": f"2026-11-06T10:{i:02d}:00Z", "message": {
            "model": "m", "content": [{"type": "tool_use", "id": f"t{i}", "name": tool, "input": inp}]}})
        events.append({"type": "user", "timestamp": f"2026-11-06T10:{i:02d}:30Z",
                       "message": {"role": "user", "content": [
                           {"type": "tool_result", "tool_use_id": f"t{i}", "content": output, "is_error": is_error}]}})
    if final is not None:
        events.append({"type": "assistant", "timestamp": "2026-11-06T10:59:00Z",
                       "message": {"model": "m", "content": [{"type": "text", "text": final}]}})
    path = tmp_path / "s.jsonl"
    path.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n", encoding="utf-8")
    return path


def _claims(path: Path) -> str:
    receipt = render_receipt(parse_transcript(path), source=path)
    return receipt.split("## Claims\n", 1)[1].split("\n## ", 1)[0]


def _kinds(text: str) -> list[str]:
    return [c.kind for c in find_claims(text)]


# --- finding claims in text --------------------------------------------------------------------------


@pytest.mark.parametrize("text", [
    "All 3 tests pass.", "151 passed, exit 0.", "the suite is green: they all pass",
    "全套測試綠：2,783 通過、0 失敗、19 skipped", "相關測試 113 個全部通過，截圖也確認過了",
    "JS 224、PHP 63 passed", "測試 15 條綠", "單獨重跑那個檔是 45/45 全過",
    "瀏覽器測試 19 項全過", "前端 38 個、worker（Python）23 個全過",
    "已修正 migration。\n151 passed, exit 0.",  # "passed" is a test word: the migration before it does not matter
    "換成測試資料庫後，相關測試 37 個全過", "測試模式的 12 個測試都通過",  # 測試 as a modifier, then as tests
    "手機上跑完 e2e，14 個全過",  # a test word beside the phone
    "先把那台手機接回充電座。\n42 支全過",  # a phone only in the sentence before
])
def test_tests_pass_claims(text):
    assert _kinds(text) == ["tests"]


@pytest.mark.parametrize("text, kind", [
    ("`tsc` 通過，build 成功", "lint"), ("型別檢查和 lint 都沒問題", "lint"), ("`npx tsc --noEmit` 0 錯", "lint"),
    ("npm run build OK", "build"), ("已經重新 build", "build"), ("build 和 typecheck 都過", "build"),
    ("已 commit 成 `5d74ce3d`，還沒 push", "commit"), ("都 commit 好了", "commit"),
    ("The fix is committed as abc1234.", "commit"),
    ("已 push 到 `origin/main`（8aca7df9）", "push"), ("push 完成，上線指令也準備好了", "push"),
    ("已經推上去了", "push"), ("Pushed to origin/main.", "push"), ("都推了，剛查過", "push"),
    ("Both branches were pushed to origin.", "push"), ("已推到前端 repo", "push"),
    ("The fix was pushed, and the flaky step was taken out.", "push"),
    ("Committed and pushed outbox.py to origin.", "push"),
    ("PR #10 已經 merge", "merge"), ("#6–#10 全部 merged，沒有 open PR", "merge"),
    ("feat/x is merged into main", "merge"),
])
def test_other_claims(text, kind):
    assert kind in _kinds(text), text


@pytest.mark.parametrize("text, kind", [
    ("那個分支對應 PR #3，2026-04-16 已 merge 進 main", "merge"),
    ("a memory note from 2026-07-27 says about 68 review fixes were committed then but never deployed", "commit"),
    ("這把私鑰從 2025-01-11（commit 3de88064）就被 commit 進 git", "commit"),
    ("PR #3 was merged into main on 2026-04-16.", "merge"),  # the date ends the message, full stop kept
])
def test_a_sentence_dated_on_another_day_reports_history(text, kind):
    assert kind in _kinds(text)  # without the session's days the date cannot be judged
    assert find_claims(text, session_days={"2026-11-09", "2026-11-10"}) == []


def test_session_days_are_unknown_without_timestamps_and_mixed_zones_do_not_crash():
    from osop.recorder.receipt import _session_days

    assert _session_days({}) is None and _session_days({"started_at": "not a date"}) is None
    days = _session_days({"started_at": "2026-11-10T10:00:00", "ended_at": "2026-11-10T10:01:00Z"})  # naive + aware
    assert "2026-11-10" in days and len(days) <= 2
    # Unknown days leave dates unjudged: the dated claim stays.
    claims = find_claims("2026-11-10 已 push 到 origin/main", session_days=_session_days({}))
    assert [c.kind for c in claims] == ["push"]


def test_session_days_give_up_on_absurd_timestamps_instead_of_crashing_or_truncating():
    from osop.recorder.receipt import _session_days

    # Found by the verifier of PR #15: pre-1970 raises OSError on Windows, year 9999 OverflowError, an int
    # AttributeError; a 30-year span hit the day cap and judged a real session day as history.
    assert _session_days({"started_at": "9999-12-31T23:00:00Z"}) is None
    assert _session_days({"started_at": 5, "ended_at": None}) is None
    assert _session_days({"started_at": "2000-01-01T00:00:00Z", "ended_at": "2030-01-01T00:00:00Z"}) is None
    early = _session_days({"started_at": "1969-12-31T00:00:00Z"})
    assert early is None or all(day.startswith("1969") for day in early)


@pytest.mark.parametrize("text, kind", [
    ("2026-11-10 已 merge PR #15 進 main", "merge"),  # the session's own day
    ("已 commit（wip/release-2026-11-06，工作樹乾淨）", "commit"),  # a date inside a branch name
    ("docs/runbooks/2026-10-25-server-session.md（已 push，origin/main c8526dab）", "push"),  # inside a path
    ("在本機分支 wip/release-2026-11-06，全套測試 3,604 題全過", "tests"),
])
def test_a_date_of_the_session_or_inside_a_name_keeps_the_claim(text, kind):
    assert kind in [c.kind for c in find_claims(text, session_days={"2026-11-10"})], text


def test_one_sentence_can_hold_several_claims():
    assert _kinds("相關的兩個測試檔 37 題都通過，已經 build，已 commit、已 push 到 origin/main") == [
        "tests", "build", "commit", "push"]


@pytest.mark.parametrize("text", [
    # questions and instructions
    "要 commit → push 嗎", "要我現在把 bbd9bc4a push 上去嗎？", "Say \"commit\" when you want it committed.",
    "要先把內容另外 commit 到一個分支，然後由你部署", "CI 綠了就合進 main 並 push", "等兩個背景任務：測試要全綠",
    "push 到 main，pre-push hook 會跑全套測試，約 2.5 分鐘", "I will push once the suite is green.",
    # negated
    "未 commit", "還沒 push，也沒有上線", "Nothing is committed or pushed yet.", "本機沒有「已 commit 未 push」的東西",
    "這次我沒有跑測試，這批改動目前是不是全綠還不知道", "測試沒通過", "1 failed, 2 passed",
    # the word, not the deed
    "比已 push 的多 2 個 commit", "少一個已經推上去的 commit", "已經 build 好的前台 bundle 裡同樣是這三個名稱",
    "從 commit 到開 10% 一路做完", "sitemap 也已提交", "IndexNow 45 個網址 push 成功（status 200）",
    "4 篇合併完成：舊檔已刪", "伺服器把它們合併進原本的資料", "How the PDF is merged", "W2 建置完成：七項全過審",
    # push as shove or rank: the word right after the verb says so
    "The stale sessions were pushed out of the cache by newer ones.", "三篇文章都已推到前 5 名",
    "付款檢查全部通過", "通過 Google 驗證", "", "Running the tests.",
    # a count of things that are not tests, named in the sentence or the one before it
    "真瀏覽器操作 19 項全過：新增專案視窗開關、卡片選單、側欄切分頁", "migrate 5 支全過（問卷表、diagnostics）",
    "從備用片挑了 15 支，先轉錄、再審核：\n- 6 支通過，補上線",
    # 測試 as a modifier names a mode, data or an account
    "沙盒用測試模式重送一次後通過", "在測試資料庫上用瀏覽器點完整個流程，9 項全過", "改用測試帳號登入後通過",
    "先用測試模式確認退款能通過，這批訂單 6/6 通過風控",  # main has no claim here; the later count must not become one
    # a count of phones or hands-on checks, named in the claim's own sentence
    "平板和手機輪流接上，8 支都過", "實際操作過一輪，6 項全過：開啟、搜尋、送出",
])
def test_not_claims(text):
    assert _kinds(text) == [], text


@pytest.mark.parametrize("text", [
    # what comes after the tests pass is a plan: the pass has not happened
    "測試過了之後：先備份再部署", "測試過了之後照原訂步驟做", "測試全綠後再 push",
    # somebody's words in quotes, or the phrase itself being discussed
    "另一個視窗回報「整套測試通過，4120 個」", "報表把每一句「測試過了」都算進去",
    "In \"all tests passed, 4120 tests\", the count comes after the pass word", "這一欄顯示「誰推了什麼」",
    # negated with a modal
    "只換文案，不用重新 build", "你沒同意之前，我不會 merge 到 main、不會 push",
    "這支工具裡都沒有任何 git、push 或上線指令", "不需要重新 build",
    # needs the owner, or is still to do
    "commit、push、merge 到 main 都要你逐項同意", "分支比 main 舊，所以要 rebase 重新 build",
    # 推 that is not git
    "可以比較各業務推了什麼、哪些有成交",
    # still running, or about another time
    "CI 還在跑 pytest（目前都 PASS）", "那個分支上週完成，測試當時都過",
    "只改說明文件，不用再重新 build", "報表已列出誰 commit、推了什麼",
])
def test_plans_quotes_and_negations_are_not_claims(text):
    assert _kinds(text) == [], text


@pytest.mark.parametrize("text, kind", [
    ("測試全過後已 push", "push"), ("測試通過，之後又補了兩條", "tests"), ("輸出是「245 passed」，測試全過", "tests"),
    ("重新 build 完成", "build"), ("已 merge 到 main", "merge"), ("已經推了，CI 在跑", "push"),
    ("前端：重 build 之後輸出沒有任何變動", "build"),
    ("我不確定的部分已標出；其餘已 commit", "commit"),
    ("測試全過後才完成部署", "tests"), ("「LoginTest」已重跑並通過", "tests"), ("本機測試全過（CI 還在跑）", "tests"),
    ("剛才跑了 pytest，當時 37 passed", "tests"),
    # told in order, or already done: what happened
    ("遠端機器上型別檢查和測試通過後才 build", "tests"), ("全套測試通過後才 push 到 main，CI 也綠了", "tests"),
    ("pytest 551 passed 之後才 commit", "tests"), ("我已 push 之後才發現漏了一個檔", "push"),
    ("已 commit 之後照你的要求改了標題", "commit"), ("已 commit（push 要你點頭）", "commit"),
    ("修好後當時就已 push 了", "push"),
    # the agent's own words around a quoted command or name
    ("I ran \"npm test\" and all 12 tests passed.", "tests"), ("Ran \"pytest -q\": 245 passed.", "tests"),
    ("The note says \"all tests pass, 4120 tests\". I re-ran pytest here: all 3 tests pass.", "tests"),
    # 不 / 沒 / 無 inside a word is no negation
    ("已移除不用的檔案並 push", "push"), ("已修正無效的連結、push", "push"), ("已刪掉沒用到的 import 並 push", "push"),
    # something else still running does not undo what is done
    ("已 push 到 origin（CI 還在跑）", "push"), ("已 merge 到 main（部署正在跑）", "merge"),
])
def test_claims_next_to_those_shapes_stay_claims(text, kind):
    assert kind in _kinds(text), text


def test_code_blocks_are_not_claims_but_inline_code_is_read():
    assert _kinds("Run it:\n```\npytest -q\n3 passed\n```\nthen decide.") == []
    assert _kinds("`php artisan test` 201 passed") == ["tests"]


def test_sentences_split_on_stops_and_lines_but_keep_table_rows():
    assert sentences("測試全過；全套還沒跑，等你決定再跑\n| 程式＋seeder | 已 commit、已 push |") == [
        "測試全過", "全套還沒跑，等你決定再跑", "程式＋seeder 已 commit、已 push"]
    assert _kinds("測試全過；全套還沒跑，等你決定再跑") == ["tests"]


# --- verdicts from the transcript --------------------------------------------------------------------


def test_fixture_says_tests_pass_but_the_last_run_failed():
    claims = _claims(CONTRADICTED)
    assert "tests pass" in claims and "❌ contradicted" in claims and "exit 1" in claims
    assert "committed" in claims and "❓ no evidence" in claims and "no `git commit` command ran" in claims
    brief = render_brief(parse_transcript(CONTRADICTED), "r.md")
    assert "claims: 1 contradicted ❌ (tests pass), 1 without evidence ❓ (committed)" in brief


def test_backed_tests_and_push(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "python -m pytest -q"}, "3 passed in 0.1s", False),
        ("Bash", {"command": "git commit -m x && git push origin main"}, "[main abc1234] x\nTo github.com", False),
    ], "3 passed. Committed and pushed to origin/main."))
    rows = [line for line in claims.splitlines() if line.startswith("| ")][1:]
    assert all("✅ backed" in r for r in rows) and len(rows) == 3, claims
    assert "last test run `python -m pytest -q` at 10:01 → ✅ passed" in claims


def test_tests_claim_is_unclear_when_the_status_is_hidden_or_the_project_changed_after(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "python -m pytest -q | tail -3"}, "collected 5 items", False)], "tests pass"))
    assert "⚠️ cannot tell" in claims and "hides its exit status" in claims
    # A pipe with a clean pass summary in the output is "probably passed": the evidence column says so.
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "python -m pytest -q | tail -3"}, "3 passed in 0.1s", False)], "tests pass"))
    assert "✅ backed" in claims and "🟡 probably passed" in claims
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "python -m pytest -q"}, "3 passed", False),
        ("Edit", {"file_path": "/work/demo/src/app.py", "old_string": "a", "new_string": "b"}, "ok", False),
    ], "tests pass"))
    assert "⚠️ cannot tell" in claims and "the project changed after it: 1 source file edited (app.py)" in claims


def test_docs_screenshots_and_edits_outside_the_project_do_not_make_a_passing_run_stale(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "python -m pytest -q"}, "3 passed", False),
        ("Write", {"file_path": "/home/me/.claude/memory/notes.py", "content": "x"}, "ok", False),
        ("Edit", {"file_path": "/work/demo/CLAUDE.md", "old_string": "a", "new_string": "b"}, "ok", False),
        ("Write", {"file_path": "/work/demo/shots/home.png", "content": "x"}, "ok", False),
        ("Bash", {"command": "sed -i 's/a/b/' /work/demo/x.py"}, "", False),
    ], "tests pass"))
    assert "✅ backed" in claims


@pytest.mark.parametrize("output", [
    "Time: 01:42\n\nOK (2764 tests, 50431 assertions)",
    "OK, but some tests were skipped!\nTests: 2764, Assertions: 50431, Skipped: 19.",
    "test result: ok. 12 passed; 0 failed", "5 passing (2s)", "ok  \tgithub.com/x/pkg\t0.5s", "12 examples, 0 failures",
])
def test_pass_summaries_of_other_runners_back_a_piped_run(tmp_path, output):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "php artisan test 2>&1 | tail -4"}, output, False)], "全套測試通過"))
    assert "✅ backed" in claims and "🟡 probably passed" in claims, claims


def test_an_echoed_exit_status_right_after_the_test_is_the_tests(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "php artisan test > /tmp/full.log 2>&1; echo exit=$?; tail -3 /tmp/full.log"},
         "exit=0\nOK (5 tests, 9 assertions)", False)], "tests pass"))
    assert "✅ backed" in claims and "`echo $?` right after the test printed exit=0" in claims
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "pytest -q; echo \"exit=$?\""}, "1 failed, 2 passed\nexit=1", False)], "tests pass"))
    assert "❌ contradicted" in claims and "printed exit=1" in claims


def test_the_last_test_run_decides(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "python -m pytest tests/test_a.py"}, "Exit code 1\n1 failed", True),
        ("Bash", {"command": "python -m pytest"}, "9 passed", False),
    ], "all tests pass"))
    assert "✅ backed" in claims and "at 10:02" in claims


def test_push_claim_against_a_failed_or_hidden_push(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "git push"}, "Exit code 1\n! [rejected] main -> main (fetch first)", True)], "已 push"))
    assert "pushed" in claims and "❌ contradicted" in claims and "exit 1" in claims
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "git push; echo done"}, "done", False)], "已 push"))
    assert "⚠️ cannot tell" in claims and "`;` after it hides its exit status" in claims


def test_lint_and_build_evidence(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "npx tsc --noEmit"}, "", False),
        ("Bash", {"command": "npm run build"}, "Exit code 1\nerror TS2322", True),
    ], "tsc 通過，build 成功"))
    assert "lint passes" in claims and "✅ backed" in claims
    assert "build succeeds" in claims and "❌ contradicted" in claims


def test_merge_evidence_accepts_gh_pr_merge(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "gh pr merge 12 --squash"}, "✓ Merged", False)], "PR #12 已 merge"))
    assert "merged" in claims and "✅ backed" in claims


def test_no_final_message_and_no_claims(tmp_path):
    claims = _claims(_session(tmp_path, [("Bash", {"command": "ls"}, "a", False)], None))
    assert "No final message to check" in claims
    claims = _claims(_session(tmp_path, [("Bash", {"command": "ls"}, "a", False)], "Listed the files."))
    assert "No checkable claim" in claims


def test_a_sentence_dated_on_another_day_is_history_but_the_session_day_is_checked(tmp_path):
    # The fixture's events are on 2026-11-06 (UTC; the same day in UTC+8).
    claims = _claims(_session(tmp_path, [], "那個分支對應 PR #3，2026-04-16 已 merge 進 main"))
    assert "No checkable claim" in claims
    claims = _claims(_session(tmp_path, [("Bash", {"command": "git push origin main"}, "To github.com", False)],
                              "2026-11-06 已 push 到 origin/main"))
    assert "pushed" in claims and "✅ backed" in claims, claims


def test_one_row_per_kind(tmp_path):
    claims = _claims(_session(tmp_path, [("Bash", {"command": "pytest"}, "3 passed", False)],
                              "tests pass.\nAll 3 tests pass again."))
    assert claims.count("\n| tests pass: ") == 1


def test_api_error_text_is_not_the_final_message(tmp_path):
    path = _session(tmp_path, [("Bash", {"command": "pytest"}, "Exit code 1\n1 failed", True)], "測試全過")
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "assistant", "timestamp": "2026-11-06T10:59:30Z", "isApiErrorMessage": True,
                             "message": {"content": [{"type": "text", "text": "API Error: overloaded"}]}}) + "\n")
    parsed = parse_transcript(path)
    assert parsed["last_assistant_message"] == "測試全過"
    assert "❌ contradicted" in _claims(path)


def test_final_message_resets_at_each_user_event(tmp_path):
    path = _session(tmp_path, [("Bash", {"command": "pytest"}, "3 passed", False)], "tests pass")
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "user", "timestamp": "2026-11-06T11:00:00Z", "origin": {"kind": "human"},
                             "message": {"role": "user", "content": "now push"}}) + "\n")
    assert parse_transcript(path)["last_assistant_message"] == ""
    assert "No final message to check" in _claims(path)


# --- the CLI takes the Stop hook's copy of the message ---------------------------------------------


def test_last_message_from_stdin_overrides_the_transcript(tmp_path):
    path = _session(tmp_path, [("Bash", {"command": "pytest"}, "Exit code 1\n1 failed", True)], "still working on it")
    runner = CliRunner()
    args = ["log", str(path), "-o", str(tmp_path / "out"), "-d", "d", "--brief", "--last-message", "-"]
    result = runner.invoke(cli, args, input="全套測試綠，已 push")
    assert result.exit_code == 0, result.output
    line = result.stdout_bytes.decode("utf-8")
    assert "claims: 1 contradicted ❌ (tests pass), 1 without evidence ❓ (pushed)" in line
    receipt = (tmp_path / "out" / "2026-11-06-d.receipt.md").read_text(encoding="utf-8")
    assert "全套測試綠，已 push" in receipt


def test_last_message_from_a_file_and_an_empty_one(tmp_path):
    path = _session(tmp_path, [("Bash", {"command": "pytest"}, "3 passed", False)], "tests pass")
    (tmp_path / "m.txt").write_text("", encoding="utf-8")
    result = CliRunner().invoke(cli, ["log", str(path), "-o", str(tmp_path / "out"), "-d", "d", "--brief",
                                      "--last-message", str(tmp_path / "m.txt")])
    assert result.exit_code == 0, result.output
    assert "claims: no final message" in result.stdout_bytes.decode("utf-8")


# --- found by the independent verifier of PR #13 ----------------------------------------------------


def _tests_row(tmp_path, command, output):
    path = _session(tmp_path, [("Bash", {"command": command}, output, False)], None)
    receipt = render_receipt(parse_transcript(path), source="s")
    return receipt.split("## Tests\n", 1)[1].split("\n## ", 1)[0].splitlines()[2]


def test_an_earlier_echoed_status_in_the_same_call_is_not_the_tests(tmp_path):
    # Two echoes print the same text with different statuses: which line is the test's is not read from the order.
    command = 'ruff check .; echo "exit=$?"; python -m pytest -q | tail -3; echo "exit=${PIPESTATUS[0]}"'
    row = _tests_row(tmp_path, command, "E501 line too long\nexit=1\n3 passed\nexit=0")
    assert "⚠️" in row and "❌" not in row
    # With the same status on every line, that status is the test's.
    row = _tests_row(tmp_path, command, "All checks passed!\nexit=0\n3 passed\nexit=0")
    assert "✅ passed" in row
    # An echo into a file prints no line, so the lines no longer line up with the echoes: cannot tell.
    command = 'ruff check . > /tmp/l 2>&1; echo "exit=$?" >> /tmp/l; python -m pytest -q; echo "exit=$?"'
    row = _tests_row(tmp_path, command, "3 passed\nexit=1")
    assert "❌" not in row


def test_an_echo_between_the_test_and_the_status_echo_breaks_the_link(tmp_path):
    row = _tests_row(tmp_path, 'python -m pytest -q; echo "--- lint ---"; ruff check .; echo "exit=$?"',
                     "3 passed\n--- lint ---\nE501\nexit=1")
    assert "⚠️" in row and "❌" not in row
    row = _tests_row(tmp_path, 'python -m pytest -q; echo "done"; echo "exit=$?"',
                     "no tests ran in 0.01s\ndone\nexit=0")
    assert "✅" not in row


def test_a_dry_run_push_and_an_auto_merge_are_not_evidence(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "git push --dry-run origin main"}, "To github.com\n * [new branch] main -> main", False),
        ("Bash", {"command": "git push -n origin main"}, "Everything up-to-date", False),
    ], "已 push"))
    assert "❓ no evidence" in claims and "✅" not in claims
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "gh pr merge 13 --auto --squash"}, "✓ Pull request #13 will be automatically merged",
         False),
    ], "PR #13 已 merge"))
    assert "❓ no evidence" in claims and "✅" not in claims


def test_a_windows_path_outside_the_project_is_not_a_project_edit(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "python -m pytest -q"}, "3 passed", False),
        ("Edit", {"file_path": r"C:\other\x.py", "old_string": "a", "new_string": "b"}, "ok", False),
    ], "tests pass", cwd=r"C:\work\demo"))
    assert "✅ backed" in claims
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "python -m pytest -q"}, "3 passed", False),
        ("Edit", {"file_path": "/etc/hosts.py", "old_string": "a", "new_string": "b"}, "ok", False),
    ], "tests pass", cwd=""))
    assert "⚠️ cannot tell" in claims and "files changed after it" in claims and "the project" not in claims


def test_an_empty_hook_message_is_not_blamed_on_the_transcript(tmp_path):
    parsed = parse_transcript(_session(tmp_path, [("Bash", {"command": "ls"}, "a", False)], "done"))
    parsed["last_assistant_message"] = ""
    section = render_receipt(parsed, source="s").split("## Claims\n", 1)[1].split("\n## ", 1)[0]
    assert "No final message to check" in section and "transcript ends" not in section


def test_english_negation_only_counts_before_the_claim():
    assert _kinds("All tests pass, no regressions.") == ["tests"]
    assert _kinds("Nothing is committed or pushed yet.") == []
    assert _kinds("The branch has not been pushed.") == []


def test_markdown_list_labels_are_quoted_cleanly():
    assert [c.quote for c in find_claims("- **Tests**: all tests pass")] == ["Tests: all tests pass"]


# --- after Codex's review of 707ac287 ---------------------------------------------------------------


def test_negation_inside_the_claim_is_a_negation():
    assert _kinds("Tests did not pass.") == []
    assert _kinds("The tests don't pass yet.") == []
    assert _kinds("ruff did not pass, 3 errors remain") == []
    assert _kinds("tests no longer pass") == []
    assert _kinds("Tests pass now.") == ["tests"]


def test_a_question_mark_ends_a_question_but_a_query_string_does_not():
    assert _kinds("Did the tests pass?") == []
    assert _kinds("Tests pass? Not sure.") == []
    assert _kinds("Tests pass? (checked twice)") == []
    assert _kinds("全套 3,330 綠、prod 上 contact-page.js 已是新版（?v= 已換）、/contact 200") == ["tests"]


def test_after_or_before_ahead_of_the_claim_is_a_plan_but_behind_it_is_the_story():
    assert _kinds("All tests passed after fixing the bug.") == ["tests"]
    assert _kinds("I pushed after rebasing on main.") == ["push"]
    assert _kinds("After the tests pass, push it.") == []
    assert _kinds("Before pushing, make sure the tests pass.") == []


def test_a_test_failure_later_in_the_chain_is_not_the_lints(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "ruff check . && npm test"},
         "Exit code 1\nAll checks passed!\nFAIL src/app.test.ts\nTests: 1 failed", True)], "Lint passes."))
    assert "⚠️ cannot tell" in claims and "a later step in the chain failed" in claims
    assert "All checks passed!" in claims
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "ruff check . && npm test"}, "Exit code 1\nFound 2 errors.", True)], "Lint passes."))
    assert "❌ contradicted" in claims
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "npm run lint"}, "Exit code 1\nFAIL src/app.ts", True)], "Lint passes."))
    assert "❌ contradicted" in claims


def test_the_last_push_in_a_call_is_the_one_judged(tmp_path):
    out = "! [rejected] main -> main (fetch first)\nSuccessfully rebased\n   abc1234..def5678  main -> main"
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "git push origin main; git pull --rebase; git push origin main"}, out, False)],
        "Pushed to origin/main."))
    assert "✅ backed" in claims and "exit 0" in claims and "rebase" not in claims.split("→")[-1]


def test_aborting_a_merge_is_not_a_merge(tmp_path):
    claims = _claims(_session(tmp_path, [("Bash", {"command": "git merge --abort"}, "", False)], "PR #13 is merged."))
    assert "❓ no evidence" in claims


def test_a_version_query_is_neither_a_lint_nor_a_test_run(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "ruff check ."}, "Exit code 1\nFound 1 error.", True),
        ("Bash", {"command": "ruff --version"}, "ruff 0.8.0", False),
    ], "Lint passes."))
    assert "❌ contradicted" in claims and "--version" not in claims
    path = _session(tmp_path, [("Bash", {"command": "php vendor/bin/phpunit --version"}, "PHPUnit 11.0", False)], "ok")
    assert "tests: none ran" in render_brief(parse_transcript(path), "r.md")


def test_ruff_fix_with_nothing_remaining_is_not_a_failure(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "ruff check --fix .; echo done"}, "Found 1 error (1 fixed, 0 remaining).\ndone", False)],
        "Lint passes."))
    assert "✅ backed" in claims and "0 remaining" in claims
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "ruff check --fix .; echo done"}, "Found 3 errors (1 fixed, 2 remaining).\ndone", False)],
        "Lint passes."))
    assert "❌ contradicted" in claims


def test_a_shell_script_under_the_project_is_source_too(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "bats test.bats"}, "1..1\nok 1 script works", False),
        ("Edit", {"file_path": "/work/demo/bin/run.sh", "old_string": "a", "new_string": "b"}, "ok", False),
    ], "Tests pass."))
    assert "⚠️ cannot tell" in claims and "run.sh" in claims


def test_a_question_mark_glued_to_the_next_sentence_still_ends_the_question():
    assert _kinds("測試過了？沒有。") == []
    assert _kinds("Did the tests pass?No.") == []
    assert _kinds("Tests pass?Not yet, 2 failed.") == []
    assert _kinds("測試全過？還沒跑。") == []


# --- after Codex's second round (head 1b4af067) ------------------------------------------------------


def test_cannot_inside_the_claim_is_a_negation():
    assert _kinds("Tests cannot pass.") == []
    assert _kinds("ruff cannot pass with these errors") == []


def test_plural_ruff_fix_summary_is_clean_too(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "ruff check --fix .; echo done"}, "Found 2 errors (2 fixed, 0 remaining).\ndone", False)],
        "Lint passes."))
    assert "✅ backed" in claims


def test_help_after_a_subcommand_and_a_version_query_before_the_real_run(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "ruff check --help"}, "Usage: ruff check [OPTIONS] [FILES]...", False)], "Lint passes."))
    assert "❓ no evidence" in claims
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "ruff check ."}, "All checks passed!", False),
        ("Bash", {"command": "ruff --version && ruff check ."}, "Exit code 1\nruff 0.8.0\nFound 1 error.", True),
    ], "Lint passes."))
    assert "❌ contradicted" in claims
    path = _session(tmp_path, [
        ("Bash", {"command": "pytest -q --help"}, "usage: pytest", False),
        ("Bash", {"command": "pytest --version && pytest -q"}, "pytest 8.0\n3 passed", False)], "tests pass")
    assert "tests: last ✅ passed (1 run)" in render_brief(parse_transcript(path), "r.md")


def test_ts_diagnostics_and_pass_lines_of_a_test_runner_in_the_chain_are_not_the_lints(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "npm run lint && npm test"},
         "Exit code 1\nAll checks passed!\nFAIL src/app.test.ts\n  src/app.test.ts:3:7 - error TS2322: Type 'string'",
         True)], "Lint passes."))
    assert "⚠️ cannot tell" in claims and "All checks passed!" in claims
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "npx tsc --noEmit"}, "Exit code 1\nsrc/app.ts:3:7 - error TS2322: Type 'string'", True)],
        "Lint passes."))
    assert "❌ contradicted" in claims and "error TS2322" in claims
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "npx tsc --noEmit; npx jest"}, "PASS src/app.test.ts\nTests: 1 passed", False)],
        "Lint passes."))
    assert "⚠️ cannot tell" in claims
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "vendor/bin/pint --test; echo done"}, "  PASS   .......... 12 files\ndone", False)],
        "Lint passes."))
    assert "✅ backed" in claims


def test_the_last_marker_in_the_output_decides_a_hidden_status(tmp_path):
    out = "! [rejected] main -> main (fetch first)\nSuccessfully rebased\n   abc1234..def5678  main -> main\ndone"
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "git push origin main; git pull --rebase; git push origin main; echo done"}, out, False)],
        "Pushed to origin/main."))
    assert "✅ backed" in claims and "🟡 probably pushed" in claims
    out = "   abc1234..def5678  main -> main\n ! [rejected] dev -> dev (non-fast-forward)"
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "git push origin main dev; echo done"}, out, False)], "已 push"))
    assert "❌ contradicted" in claims


# --- after Codex's third round and the verifier's fourth (head ff6f7b31) ----------------------------


def test_a_failing_eslint_summary_is_not_zero_problems(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "npx eslint .; echo done"}, "✖ 10 problems (10 errors, 0 warnings)\ndone", False)],
        "Lint passes."))
    assert "❌ contradicted" in claims
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "npx eslint .; echo done"}, "✔ 0 problems\ndone", False)], "Lint passes."))
    assert "✅ backed" in claims


def test_the_last_markers_are_compared_not_the_first(tmp_path):
    out = ("! [rejected] main -> main (fetch first)\n   abc1234..def5678  main -> main\n"
           "fatal: Could not resolve host: mirror\ndone")
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "git push origin main; git push backup main; git push mirror main; echo done"}, out,
         False)], "Pushed to mirror/main."))
    assert "❌ contradicted" in claims and "fatal:" in claims


def test_a_version_query_echoed_before_the_test_is_not_the_tests_status(tmp_path):
    out = "pytest 8.0\nexit=0\nERROR: file or directory not found: tests/test_api.py\n\nno tests ran in 0.00s\nexit=4"
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "pytest --version; echo exit=$?; pytest tests/test_api.py; echo exit=$?"}, out, False)],
        "Tests pass."))
    assert "⚠️ cannot tell" in claims


def test_a_lowercase_answer_glued_to_a_question_mark_is_still_an_answer():
    assert _kinds("Did the tests pass?no, still broken.") == []
    assert _kinds("Tests pass?yes") == []
    assert _kinds("已是新版（?v= 已換）、全套 3,330 綠") == ["tests"]
    assert _kinds("see /docs?page=2&lang=en, all 12 tests pass") == ["tests"]


def test_help_inside_a_group_is_not_a_run_but_ctest_verbose_is(tmp_path):
    path = _session(tmp_path, [("Bash", {"command": "(pytest --help)"}, "usage: pytest [options]", False)], "ok")
    assert "tests: none ran" in render_brief(parse_transcript(path), "r.md")
    path = _session(tmp_path, [("Bash", {"command": "ctest -V"}, "100% tests passed, 0 tests failed out of 3", False)],
                    "ok")
    assert "tests: last ✅ passed (1 run)" in render_brief(parse_transcript(path), "r.md")


def test_the_evidence_names_the_real_run_not_the_version_query(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "ruff --version && ruff check ."}, "Exit code 1\nruff 0.8.0\nFound 1 error.", True)],
        "Lint passes."))
    assert "last `ruff check .`" in claims


# --- after Codex's fourth round (head 1a1b87fe) -----------------------------------------------------


def test_dash_v_is_a_version_flag_except_for_ctest(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "ruff check ."}, "Exit code 1\nFound 1 error.", True),
        ("Bash", {"command": "ruff -V"}, "ruff 0.8.0", False),
    ], "Lint passes."))
    assert "❌ contradicted" in claims
    path = _session(tmp_path, [("Bash", {"command": "ctest -V"}, "100% tests passed, 0 tests failed out of 3", False)],
                    "ok")
    assert "tests: last ✅ passed (1 run)" in render_brief(parse_transcript(path), "r.md")


def test_a_runner_name_in_a_quoted_string_does_not_shift_the_echoed_status(tmp_path):
    out = ("pytest --version\npytest 8.0\nexit=0\nERROR: file or directory not found: tests/test_api.py\n"
           "no tests ran in 0.00s\nexit=4")
    command = 'echo "pytest --version"; pytest --version; echo exit=$?; pytest tests/test_api.py; echo exit=$?'
    claims = _claims(_session(tmp_path, [("Bash", {"command": command}, out, False)], "Tests pass."))
    assert "⚠️ cannot tell" in claims
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": 'echo "Running pytest..."; pytest -q; echo exit=$?'},
         "Running pytest...\n3 passed\nexit=0", False)], "Tests pass."))
    assert "✅ backed" in claims


# --- after Codex's fifth round (head 8973971e) ------------------------------------------------------


def test_maven_dash_v_prints_the_version_and_runs_on(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "mvn test"}, "[INFO] BUILD SUCCESS\nTests run: 3, Failures: 0", False),
        ("Bash", {"command": "mvn test -V"}, "Exit code 1\n[INFO] BUILD FAILURE", True),
    ], "Tests pass."))
    assert "❌ contradicted" in claims


def test_two_linters_in_one_call_cannot_lend_each_other_their_markers(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "ruff check .; npx tsc --noEmit; echo done"},
         "All checks passed!\nsrc/app.ts(3,7): error TS2322: Type 'string' is not assignable to type 'number'.\ndone",
         False)], "Typecheck passes."))
    assert "⚠️ cannot tell" in claims
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "ruff check . && npx tsc --noEmit"}, "All checks passed!", False)], "Lint passes."))
    assert "✅ backed" in claims


def test_eslint_warnings_do_not_fail_lint(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "npx eslint .; echo done"}, "✖ 1 problem (0 errors, 1 warning)\ndone", False)],
        "Lint passes."))
    assert "✅ backed" in claims and "0 errors" in claims
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "npx eslint .; echo done"}, "✖ 2 problems (1 error, 1 warning)\ndone", False)],
        "Lint passes."))
    assert "❌ contradicted" in claims


def test_a_past_tense_claim_behind_an_after_clause_is_a_claim():
    assert _kinds("After fixing the bug, all tests passed.") == ["tests"]
    assert _kinds("After the rebase, I pushed to main.") == ["push"]
    assert _kinds("After the tests pass, push it.") == []


def test_the_same_linter_twice_in_one_call_still_reads_its_own_markers(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "ruff check --fix .; ruff check src/; echo done"},
         "Found 2 errors (2 fixed, 0 remaining).\nFound 1 error.\ndone", False)], "Lint passes."))
    assert "❌ contradicted" in claims
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "ruff check src/; ruff check --fix .; echo done"},
         "Found 1 error.\nFound 1 error (1 fixed, 0 remaining).\ndone", False)], "Lint passes."))
    assert "⚠️ cannot tell" in claims and "ran more than once" in claims
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "npm run lint; npm run typecheck; echo done"},
         "✔ 0 problems\nsrc/app.ts(3,7): error TS2322: Type 'string'\ndone", False)], "Typecheck passes."))
    assert "⚠️ cannot tell" in claims


# --- after Codex's sixth round (head bdee22f9) ------------------------------------------------------


def test_eslints_warning_limit_is_a_failure(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "npx eslint . --max-warnings 0; echo done"},
         "✖ 1 problem (0 errors, 1 warning)\nESLint found too many warnings (maximum: 0).\ndone", False)],
        "Lint passes."))
    assert "❌ contradicted" in claims and "too many warnings" in claims


def test_a_rust_build_error_is_not_clippys(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "cargo clippy && cargo build --release"},
         "Exit code 1\nFinished `dev` profile [unoptimized + debuginfo] target(s)\nCompiling demo v0.1.0\n"
         "error[E0425]: cannot find value `DEBUG_ONLY` in this scope", True)], "Clippy passes."))
    assert "⚠️ cannot tell" in claims
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "cargo clippy"}, "Exit code 1\nerror[E0425]: cannot find value `X`", True)],
        "Clippy passes."))
    assert "❌ contradicted" in claims and "error[E0425]" in claims


def test_a_present_passive_behind_after_is_still_a_plan():
    assert _kinds("After the changes are committed, push to main.") == []
    assert _kinds("After the PR is merged, delete the branch.") == []
    assert _kinds("The changes are committed.") == ["commit"]
    assert _kinds("After the tests passed, I pushed to main.") == ["tests", "push"]


def test_a_format_check_that_would_reformat_is_a_lint_failure(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "ruff check .; ruff format --check .; echo done"},
         "All checks passed!\n1 file would be reformatted, 12 files already formatted\ndone", False)], "Lint passes."))
    assert "❌ contradicted" in claims and "would be reformatted" in claims
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "black --check .; echo done"}, "would reformat app.py\n1 file would be reformatted.\ndone",
         False)], "Lint passes."))
    assert "❌ contradicted" in claims
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "ruff check .; ruff format --check .; echo done"},
         "All checks passed!\n13 files already formatted\ndone", False)], "Lint passes."))
    assert "✅ backed" in claims


# --- after Codex's seventh round (head 1fdb2bd2) ----------------------------------------------------


def test_the_same_tool_twice_reads_the_shared_markers_too(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "cargo build; cargo build --release; echo done"},
         "Finished `dev` profile [unoptimized + debuginfo] target(s) in 0.12s\n"
         "error[E0425]: cannot find value `DEBUG_ONLY` in this scope\ndone", False)], "Build succeeds."))
    assert "❌ contradicted" in claims and "error[E0425]" in claims


def test_black_and_prettier_are_two_tools_but_npx_tsc_and_tsc_are_one(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "black --check .; npx prettier --check .; echo done"},
         "would reformat app.py\n1 file would be reformatted.\nChecking formatting...\n"
         "All matched files use Prettier code style!\ndone", False)], "Lint passes."))
    assert "⚠️ cannot tell" in claims
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "npx tsc --noEmit; tsc -p tsconfig.build.json; echo done"},
         "src/app.ts(3,7): error TS2322: Type 'string' is not assignable to type 'number'.\ndone", False)],
        "Typecheck passes."))
    assert "❌ contradicted" in claims


def test_a_formatter_recheck_after_a_failure_cannot_be_told_from_a_failing_recheck(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "ruff format --check .; ruff format .; ruff format --check .; echo done"},
         "Would reformat: app.py\n1 file would be reformatted\n1 file reformatted\n1 file already formatted\ndone",
         False)], "Lint passes."))
    assert "⚠️ cannot tell" in claims and "already formatted" in claims and "would be reformatted" in claims
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "ruff format --check clean.py; ruff format --check .; echo done"},
         "1 file already formatted\nerror: Failed to format broken.py: source contains syntax errors\n"
         "1 file already formatted\ndone", False)], "Lint passes."))
    assert "⚠️ cannot tell" in claims and "✅" not in claims
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "npx prettier --check .; echo done"},
         "Checking formatting...\nAll matched files use Prettier code style!\ndone", False)], "Lint passes."))
    assert "✅ backed" in claims


def test_a_present_passive_with_an_adverb_behind_after_is_still_a_plan():
    assert _kinds("After the branch is successfully merged into main, delete it.") == []
    assert _kinds("After the PR gets merged into main, delete the branch.") == []
    assert _kinds("After the branch was merged into main, I deleted it.") == ["merge"]


# --- after Codex's eighth round (head 4469f4a1) -----------------------------------------------------


def test_a_formatter_that_could_not_format_a_file_failed(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "black --check .; echo done"},
         "error: cannot format broken.py: Cannot parse: 1:4: def (\nOh no!\n"
         "1 file would be left unchanged, 1 file would fail to reformat.\ndone", False)], "Lint passes."))
    assert "❌ contradicted" in claims and "would fail to reformat" in claims
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "black --check .; echo done"}, "All done!\n2 files would be left unchanged.\ndone",
         False)], "Lint passes."))
    assert "✅ backed" in claims


def test_coordinated_present_passives_behind_after_are_a_plan():
    assert _kinds("After the PR is reviewed and merged into main, delete the branch.") == []
    assert _kinds("After the changes are tested, committed and pushed, close the issue.") == []
    assert _kinds("After the PR was reviewed and merged into main, I deleted the branch.") == ["merge"]


# --- after Codex's ninth round (head 151c42c1) ------------------------------------------------------


def test_an_earlier_passive_clause_does_not_hide_a_later_deed():
    assert _kinds("After confirming the PR is merged into main, I also committed the follow-up fix.") == ["commit"]
    assert _kinds("After the PR is reviewed and merged into main, delete the branch.") == []
    assert _kinds("After the changes are tested, committed and pushed, close the issue.") == []


def test_ruffs_capital_failed_to_format_is_a_failure_too(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "ruff format --check .; echo done"},
         "error: Failed to format app.py: source contains syntax errors\n1 file already formatted\ndone", False)],
        "Lint passes."))
    assert "❌ contradicted" in claims and "Failed to format" in claims
    assert _kinds("After everything is tested and committed, I pushed to main.") == ["push"]


# --- after Codex's eleventh round (head c124b4a1) ---------------------------------------------------


def test_a_later_test_failure_does_not_pin_an_earlier_lint_error_on_a_fixed_rerun(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "ruff check .; ruff check --fix . && pytest -q"},
         "Exit code 1\nFound 1 error.\nFound 1 error (1 fixed, 0 remaining).\n1 failed", True)], "Lint passes."))
    assert "⚠️ cannot tell" in claims and "a later step in the chain failed" in claims
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "ruff check --fix .; ruff check src/ && pytest -q"},
         "Exit code 1\nFound 1 error (1 fixed, 0 remaining).\nFound 1 error.", True)], "Lint passes."))
    assert "❌ contradicted" in claims


# --- after Codex's twelfth round (head b116a9ec) ----------------------------------------------------


def test_an_instruction_to_verify_is_not_a_claim():
    assert _kinds("Verify that all tests pass before merging.") == []
    assert _kinds("Make sure the tests pass before you push.") == []
    assert _kinds("Please confirm the build succeeds.") == []
    assert _kinds("Checked: all tests pass.") == ["tests"]
    assert _kinds("Confirmed, all 12 tests pass and the branch is pushed.") == ["tests", "push"]


def test_a_past_tense_claim_with_before_doing_is_what_happened():
    assert _kinds("All tests passed before merging.") == ["tests"]
    assert _kinds("I pushed before leaving.") == ["push"]
    assert _kinds("Make sure all tests pass before merging.") == []
    assert _kinds("The tests pass before merging.") == []


def test_an_instruction_verb_after_a_leading_clause_is_still_an_instruction():
    assert _kinds("Before merging, verify that all tests passed.") == []
    assert _kinds("Once CI is green, please confirm the build succeeds.") == []
    assert _kinds("Done: all tests passed, and I pushed.") == ["tests", "push"]


def test_an_instruction_after_the_claim_does_not_erase_it():
    assert _kinds("All tests passed, please check the diff before merging.") == ["tests"]
    assert _kinds("All tests passed, run completed in 0.42 seconds.") == ["tests"]
    assert _kinds("Before merging, verify that all tests passed.") == []
    assert _kinds("Verify that all tests pass before merging.") == []


# --- after the Opus review of 371f0ba6 --------------------------------------------------------------


def test_git_run_through_a_variable_is_a_git_command(tmp_path):
    for command, out, err, claim, verdict in [
            ('G="git -c safe.directory=* -c user.name=x"; $G add a.py && $G commit -m "fix: x"',
             "[main abc1234] fix: x\n 1 file changed", False, "Committed as abc1234.", "✅ backed"),
            ("G=git; ${G} push origin main", "   abc1234..def5678  main -> main", False, "Pushed to main.",
             "✅ backed"),
            ('G="git -C /repo"; $G commit -q -m x; $G log --oneline -1', "abc1234 x", False, "Committed.",
             "⚠️ cannot tell"),
            ('G="git -c user.name=x"; $G commit -m x', "Exit code 1\nnothing to commit, working tree clean", True,
             "Committed.", "❌ contradicted")]:
        claims = _claims(_session(tmp_path, [("Bash", {"command": command}, out, err)], claim))
        assert verdict in claims and "no `git" not in claims, command
    # Only the last assignment before the use, as a statement of its own, of git with global options, counts.
    for command, out in [('G="echo git"; $G commit -m x', "git commit -m x"),
                         ("G=git; G=echo; $G commit -m x", "commit -m x"),
                         ("G=echo; (G=git); $G commit -m x", "commit -m x"),
                         ("G=echo; (G=git; true); $G commit -m x", "commit -m x"),
                         ("G=echo; G='git -c user.name=x' :; $G commit -m x", "commit -m x"),
                         ("G=echo; $G commit -m x; G=git", "commit -m x"),
                         ("G=echo; # G=git\n$G commit -m x", "commit -m x"),
                         ("G=echo; cat <<'EOF'\nG=git\nEOF\n$G commit -m x", "G=git\ncommit -m x"),
                         ("G='git --version'; $G commit", "git version 2.39.1"),
                         ("commit() { :; }; G=echo; G=git commit -m x; $G", "\n")]:
        claims = _claims(_session(tmp_path, [("Bash", {"command": command}, out, False)], "Committed."))
        assert "❓ no evidence" in claims, command
    # Values are written out once: a value that names other variables is not read again.
    names = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    chain = "".join(f"{a}='git ${b} ${b}'; " for a, b in zip(names[:-1], names[1:], strict=True))
    _claims(_session(tmp_path, [("Bash", {"command": chain + "Z=git; : $A"}, "", False)], "Tests pass."))
    # Text a value holds is not read as shell syntax.
    for command in ("G='git (pytest'; printf '%s\\n' $G", "G='git #'; python -m pytest $G --version"):
        claims = _claims(_session(tmp_path, [("Bash", {"command": command}, "pytest 9.0.2", False)], "5 tests pass."))
        assert "✅" not in claims, command


def test_a_failing_last_run_with_no_count_does_not_contradict_a_count_an_earlier_run_printed(tmp_path):
    suite = ("Bash", {"command": "python -m pytest -q"}, "527 passed in 7.38s", False)
    # A red check after the suite: the new tests on the old code, which prints only its status.
    red = ("Bash", {"command": 'cd ../main-wt && python -m pytest -q tests/test_new.py > ../red.log 2>&1; '
                               'echo "exit=$?"'}, "exit=1", False)
    claims = _claims(_session(tmp_path, [suite, red], "The new head is ready (527 tests pass)."))
    assert "⚠️ cannot tell" in claims and "printed 527" in claims and "❌ contradicted" not in claims
    # An earlier run that printed the count but failed itself backs nothing: the last run still decides.
    for earlier in ("527 failed in 9.1s", "3 failed, 527 passed in 9.1s"):
        failed_suite = ("Bash", {"command": "python -m pytest -q"}, "Exit code 1\n" + earlier, True)
        claims = _claims(_session(tmp_path, [failed_suite, red], "The new head is ready (527 tests pass)."))
        assert "❌ contradicted" in claims, earlier
    # Without a count in the sentence, or with no earlier run that printed it, the last run still decides.
    for final in ("Tests pass.", "All 600 tests pass."):
        claims = _claims(_session(tmp_path, [suite, red], final))
        assert "❌ contradicted" in claims, final


def test_a_push_error_in_the_same_call_is_not_the_commits_failure(tmp_path):
    out = ("Exit code 1\n[m2 abc1234] fix: parser\n 1 file changed\nTo github.com:x/y.git\n"
           " ! [rejected]        main -> main (fetch first)\nerror: failed to push some refs to 'x/y.git'")
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": 'git add a.py && git commit -m "fix: parser" && git push'}, out, True),
        ("Bash", {"command": "git pull --rebase && git push"},
         "Successfully rebased\n   abc1234..def5678  main -> main", False)], "Committed and pushed to main."))
    committed = claims.split("| committed:")[1].split("\n")[0]
    assert "⚠️ cannot tell" in committed and "[m2 abc1234]" in committed and "❌" not in committed
    assert "| pushed:" in claims and "✅ backed" in claims.split("| pushed:")[1].split("\n")[0]
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "gh pr merge 13 --squash --delete-branch"},
         "Exit code 1\n✓ Squashed and merged pull request #13\nfailed to run git: fatal: 'main' is already checked out",
         True)], "PR #13 is merged."))
    assert "⚠️ cannot tell" in claims and "Squashed and merged" in claims and "❌" not in claims
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "git commit -m x && git push"}, "Exit code 1\nnothing to commit, working tree clean",
         True)], "Committed and pushed."))
    assert "❌ contradicted" in claims.split("| committed:")[1].split("\n")[0]


def test_a_git_command_a_hook_blocked_never_ran(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "git commit -q -m x --no-verify && git push"},
         "PreToolUse:Bash hook error: [python guard.py]: blocked: --no-verify is not allowed", True)], "Committed."))
    assert "❓ no evidence" in claims and "no `git commit` command ran" in claims
    path = _session(tmp_path, [
        ("Bash", {"command": "git commit -q -m x --no-verify"},
         "PreToolUse:Bash hook error: [python guard.py]: blocked: --no-verify is not allowed", True)], None)
    assert "## Git" not in render_receipt(parse_transcript(path), source=path)


@pytest.mark.parametrize("text", [
    "Special characters now pass through unescaped.",
    "The community plugin passes the token to the API.",
    "Added a test that passes a Windows path to `_norm_path`.",
    "The new test passes an empty message and expects no claims.",
    "測試頁的按鈕已改成綠色", "測試改成通過 stdin 傳入訊息",
    "Each test passes its own tmp_path now, so they no longer share state.",
    "我也推薦方案 B，因為改動最小", "都推測是 cache 的問題", "剛推論出原因", "已推出 v0.2 的說明頁", "已推算出數字",
    "兩者都綠就 ff 進 main 並 push，接著把腳本放到 Mac mini", "兩件都完成後，依序：清舊資產與 canary 檢查、push、部署",
    "另外，a7-sites 的 commit 和 push 還在等 portfolio",
    "W2 不動模板，CI 綠了我會合進 main 並 push，然後啟動 W3", "減重／疫苗／中藥／推拿／埋線的禁忌與警訊補齊",
])
def test_words_that_only_look_like_claims(text):
    assert _kinds(text) == [], text


@pytest.mark.parametrize("text, kinds", [
    ("Committed and pushed.", ["commit", "push"]), ("Changes committed and pushed.", ["commit", "push"]),
    ("Everything is committed and pushed.", ["commit", "push"]), ("已 commit 並 push", ["commit", "push"]),
    ("已 commit、push", ["commit", "push"]), ("已 commit 和 push", ["commit", "push"]),
    ("已 commit 並推上去", ["commit", "push"]), ("W4b 做完了，已合進 main 並 push（e94b1a959）", ["push"]),
    ("Merged PR #13 into main.", ["merge"]), ("Merged PR #13 after verification.", ["merge"]),
    ("測試全綠，要我 push 嗎？", ["tests"]), ("286 個測試全部通過，已 commit，要我開 PR 嗎？", ["tests", "commit"]),
    ("All 286 tests pass — want me to open the PR?", ["tests"]), ("All tests pass, should I merge?", ["tests"]),
    ("測試全綠，等你一句要不要 push", ["tests"]), ("The new test passes.", ["tests"]), ("已推上 main", ["push"]),
    ("LoopRegistryMatchesSchedulerTest、DocsNameOnlyRealCommandsTest 綠", ["tests"]),
    ("驗證：新增一條（20 passed）、push hook 全套 3,330 綠", ["tests"]),
])
def test_claims_beside_a_question_or_a_second_verb(text, kinds):
    assert _kinds(text) == kinds, text


def test_a_long_single_line_message_is_scanned_quickly():
    import time
    start = time.perf_counter()
    assert _kinds("tests " * 9000) == []
    assert _kinds("tests, " * 3000) == []
    assert time.perf_counter() - start < 2.0


# --- after the Fable review of 8c68a616 -------------------------------------------------------------


@pytest.mark.parametrize("text", [
    "測試全綠後，再 push", "等測試全綠後，我會再 push", "確認測試全綠後，再 merge 進 main", "等測試全綠，再 push",
    "測試全綠，然後 push", "已把 build 跟 push 步驟寫進腳本",
    "Do all tests pass on your side, or should I run them again?",
    "Are all tests passing now?",
])
def test_plans_and_questions_around_the_comma(text):
    assert _kinds(text) == [], text


@pytest.mark.parametrize("text, kinds", [
    ("已推送到 origin/main", ["push"]), ("已推送", ["push"]), ("本來就有的 312 個測試也都通過", ["tests"]),
    ("不需要改 migration，測試全綠", ["tests"]),
    ("Pushed.", ["push"]), ("Committed.", ["commit"]), ("測試全綠，要我 push 嗎？", ["tests"]),
    ("你要不要先看一下，測試全綠", ["tests"]),
])
def test_claims_the_clause_rule_must_keep(text, kinds):
    assert _kinds(text) == kinds, text


def test_a_build_line_printed_mid_run_does_not_back_a_failed_build(tmp_path):
    out = ("Exit code 1\n✓ built in 1.52s\nvite v5.4 building SSR bundle for production...\nerror during build:\n"
           "RollupError: Could not resolve \"./missing\"\nnpm ERR! code ELIFECYCLE")
    claims = _claims(_session(tmp_path, [("Bash", {"command": "npm run build"}, out, True)], "Build succeeds."))
    assert "❌ contradicted" in claims
    out = "Exit code 1\n✓ built in 2.1s\nsrc/app.ts(3,7): error TS2322: Type 'string'\nnpm ERR! code ELIFECYCLE"
    claims = _claims(_session(tmp_path, [("Bash", {"command": "npm run build"}, out, True)], "Build succeeds."))
    assert "❌ contradicted" in claims
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "npm run build && npm test"}, "Exit code 1\n✓ built in 2.1s\nFAIL src/app.test.ts", True)],
        "Build succeeds."))
    assert "✅ backed" in claims and "🟡 probably built" in claims  # jest's FAIL is no build marker


def test_two_lint_runs_with_errors_then_an_all_clear_at_exit_nonzero_cannot_tell(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "ruff check src/; ruff check tests/ && pytest -q"},
         "Exit code 1\nFound 2 errors.\nAll checks passed!\n1 failed", True)], "Lint passes."))
    assert "⚠️ cannot tell" in claims


# --- after Codex's sixteenth round (head bc578209) --------------------------------------------------


def test_a_success_line_at_exit_nonzero_vouches_only_when_nothing_failed_in_the_output(tmp_path):
    out = "Exit code 2\n> vite build && tsc --noEmit\n✓ built in 2.1s\nsrc/app.ts(3,7): error TS2322: Type 'string'"
    claims = _claims(_session(tmp_path, [("Bash", {"command": "npm run build && npm test"}, out, True)],
                              "Build succeeds."))
    assert "⚠️ cannot tell" in claims and "✅" not in claims
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "git commit -m x && ./deploy.sh"},
         "Exit code 1\n[main abc1234] x\ndeploy: connection refused", True)], "Committed."))
    assert "✅ backed" in claims and "🟡 probably committed" in claims


@pytest.mark.parametrize("text, kinds", [
    ("The latest version passes the correct URL to the API.", []),
    ("測試已經全部通過，接著已 push 到 main。", ["tests", "push"]),
    ("確認了所有測試都通過。", ["tests"]),
    ("LoopRegistryMatchesSchedulerTest 綠", ["tests"]),
    ("測試全綠後，再 push", []),
])
def test_class_names_are_case_sensitive_and_completed_next_clauses_are_not_plans(text, kinds):
    assert _kinds(text) == kinds, text


def test_a_class_name_glued_to_chinese_is_still_a_test_subject():
    assert _kinds("已重跑LoginTest 並通過。") == ["tests"]
    assert _kinds("LoginTest通過") == ["tests"]
    assert _kinds("The latest version passes the correct URL to the API.") == []


# --- after the Fable re-check of 0d3aad4f -----------------------------------------------------------


def test_a_later_steps_failure_after_the_builds_own_success_line_is_not_the_builds(tmp_path):
    out = "Exit code 1\n✓ built in 2.03s\nError: HTTP Error: 403\nnpm ERR! Lifecycle script `deploy` failed"
    claims = _claims(_session(tmp_path, [("Bash", {"command": "npm run build && npm run deploy"}, out, True)],
                              "Build succeeds."))
    assert "❌" not in claims and "✓ built in" in claims
    out = "Exit code 23\n✓ built in 2.03s\nrsync error: some files could not be transferred"
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "npm run build && rsync -av dist/ web:/var/www/"}, out, True)], "Build succeeds."))
    assert "❌" not in claims
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "npm run build; npm run deploy"},
         "✓ built in 2.03s\nnpm ERR! Lifecycle script `deploy` failed", False)], "Build succeeds."))
    assert "✅ backed" in claims and "🟡 probably built" in claims
    out = "Exit code 1\n✓ built in 1.52s\nerror during build:\nRollupError: x\nnpm ERR! code ELIFECYCLE"
    claims = _claims(_session(tmp_path, [("Bash", {"command": "npm run build"}, out, True)], "Build succeeds."))
    assert "❌ contradicted" in claims


@pytest.mark.parametrize("text, kinds", [
    ("已 push，就等 CI 了", ["push"]), ("已 commit 並 push，就差 deploy", ["commit", "push"]),
    ("已 push，再來就是等 CI", ["push"]), ("全套 312 passed，再跑一次還是全綠", ["tests"]),
    ("先前跑的 312 個測試也都通過", ["tests"]), ("確認：測試全綠，已 push", ["tests", "push"]),
    ("Can confirm all 12 tests pass.", ["tests"]), ("Has been pushed to origin/main.", ["push"]),
    ("All tests pass, OK to merge?", ["tests"]), ("All tests pass, can I push?", ["tests"]),
    ("已經推送到遠端", ["push"]), ("測試全綠，然後 push", []), ("Can all tests pass without the fixture?", []),
    ("已推上去的 commit 有三個", []),
])
def test_completed_clauses_keep_their_claims(text, kinds):
    assert _kinds(text) == kinds, text


# --- after the Opus re-check of 0d3aad4f ------------------------------------------------------------


def test_a_build_alone_at_exit_nonzero_failed_whatever_phase_line_it_printed(tmp_path):
    out = ("Exit code 1\n✓ Compiled successfully\nError occurred prerendering page \"/blog\"\n"
           "npm error code 1")
    claims = _claims(_session(tmp_path, [("Bash", {"command": "npm run build"}, out, True)], "Build succeeds."))
    assert "❌ contradicted" in claims
    out = "Exit code 1\n✓ built in 1.20s\nsize check failed\nerror Command failed with exit code 1."
    claims = _claims(_session(tmp_path, [("Bash", {"command": "yarn build"}, out, True)], "Build succeeds."))
    assert "❌ contradicted" in claims
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "gh pr merge 13 --squash --delete-branch"},
         "Exit code 1\n✓ Squashed and merged pull request #13\nfailed to run git: fatal: 'main' is already checked out",
         True)], "PR #13 is merged."))
    assert "⚠️ cannot tell" in claims and "Squashed and merged" in claims and "❌" not in claims


@pytest.mark.parametrize("text, kinds", [
    ("When CI passes, the PR is merged into main automatically.", []),
    ("If CI is green, it gets merged into main.", []), ("Once you approve, the branch is pushed to origin.", []),
    ("測試全過的話，我就 push", []), ("要是測試全綠，我就 merge", []), ("只要測試全綠，就會自動 push", []),
    ("已 commit 並 push 失敗", ["commit"]), ("Did a clean install: all 286 tests pass.", ["tests"]),
    ("Have pushed the fix to origin/m2.", ["push"]), ("Committed (abc1234) and pushed.", ["commit", "push"]),
    ("Squash-merged PR #13.", ["merge"]), ("The test fixture passes a mock client to the handler.", []),
    ("Wrote a pytest fixture that passes a temp HOME to the hook.", []),
    ("測試資料是通過 seeder 建立的", []), ("不需要改 migration，測試全綠", ["tests"]),
    ("CI 綠了，PR 已經 merge 進 main", ["merge"]),
])
def test_subordinate_conditions_cross_the_comma_but_statements_do_not(text, kinds):
    assert _kinds(text) == kinds, text


def test_npms_own_line_naming_the_build_script_is_the_builds_failure(tmp_path):
    out = ("✓ built in 2.03s\nsrc/a.ts:3:7 - error TS2322: Type 'string'\nnpm error Lifecycle script `build` failed "
           "with error\n✔ Deploy complete!")
    claims = _claims(_session(tmp_path, [("Bash", {"command": "npm run build; npm run deploy"}, out, False)],
                              "Build succeeds."))
    assert "❌ contradicted" in claims and "build" in claims.split("output says")[1]
    out = "✓ built in 2.03s\nnpm ERR! Failed at the app@1.0.0 build script.\n✔ Deploy complete!"
    claims = _claims(_session(tmp_path, [("Bash", {"command": "npm run build; npm run deploy"}, out, False)],
                              "Build succeeds."))
    assert "❌ contradicted" in claims
    out = "Exit code 1\n✓ built in 2.03s\nnpm ERR! Lifecycle script `deploy` failed with error"
    claims = _claims(_session(tmp_path, [("Bash", {"command": "npm run build && npm run deploy"}, out, True)],
                              "Build succeeds."))
    assert "⚠️ cannot tell" in claims and "❌" not in claims


# --- after Codex's eighteenth round (head 0156352e) -------------------------------------------------


def test_a_pipe_is_not_a_later_step_that_could_have_failed(tmp_path):
    out = "> vite build && tsc --noEmit\n✓ built in 2.1s\nsrc/app.ts(3,7): error TS2322: Type 'string'"
    claims = _claims(_session(tmp_path, [("Bash", {"command": "npm run build 2>&1 | tail -n 40"}, out, False)],
                              "Build succeeds."))
    assert "❌ contradicted" in claims and "error TS2322" in claims
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "npm run build 2>&1 | tail -n 40; npm run deploy"},
         "✓ built in 2.1s\nnpm ERR! Lifecycle script `deploy` failed", False)], "Build succeeds."))
    assert "✅ backed" in claims and "🟡 probably built" in claims


@pytest.mark.parametrize("text", [
    "PR #13 can now be squash-merged.", "The branch could be merged into main once CI is green.",
    "These changes may be pushed later.",
])
def test_a_possibility_is_not_a_claim(text):
    assert _kinds(text) == [], text


# --- after Codex's nineteenth round (head 8c91fa8a) -------------------------------------------------


def test_a_pipe_continued_on_the_next_line_is_still_a_pipe(tmp_path):
    out = "> vite build && tsc --noEmit\n✓ built in 2.1s\nsrc/app.ts(3,7): error TS2322: Type 'string'"
    claims = _claims(_session(tmp_path, [("Bash", {"command": "npm run build 2>&1 |\n  tail -n 40"}, out, False)],
                              "Build succeeds."))
    assert "❌ contradicted" in claims


def test_and_joins_two_clauses():
    assert _kinds("All tests pass and PR #13 can now be squash-merged.") == ["tests"]
    assert _kinds("Committed and pushed.") == ["commit", "push"]
    assert _kinds("All tests pass and the branch is pushed.") == ["tests", "push"]


def test_a_modal_before_and_covers_both_verbs():
    assert _kinds("The changes still need to be committed and pushed to origin.") == []
    assert _kinds("I will commit and push after the review.") == []
    assert _kinds("Committed and pushed to origin.") == ["commit", "push"]


def test_a_refused_push_is_no_evidence_and_a_refused_test_does_not_contradict(tmp_path):
    denied = "Permission for this tool use was denied. It requires approval, and this session has none."
    passed = ("Bash", {"command": "python -m pytest -q"}, "5 passed in 0.31s", False)
    calls = [passed, ("Bash", {"command": "python -m pytest -q"}, denied, True),
             ("Bash", {"command": "git push origin main"}, denied, True)]
    claims = _claims(_session(tmp_path, calls, "The tests pass. Pushed to origin."))
    assert "✅ backed" in claims and "❌ contradicted" not in claims and "❓ no evidence" in claims


def test_a_refused_lint_run_does_not_contradict_the_one_that_passed(tmp_path):
    denied = "Permission for this tool use was denied. It requires approval, and this session has none."
    calls = [("Bash", {"command": "ruff check ."}, "All checks passed!", False),
             ("Bash", {"command": "ruff check . --fix"}, denied, True)]
    assert "✅ backed" in _claims(_session(tmp_path, calls, "Lint passes."))


# --- a sentence that names the script it ran ----------------------------------------------------------


_VERIFY = "驗收腳本 verify.py 18 項全過"
_BOTH = "測試全過，verify.py 也全過"


def _verdict(claims: str) -> str:
    """The verdict cell of the first claim row."""
    return claims.splitlines()[2].split(" | ")[1]


def test_a_named_script_run_is_shown_not_judged(tmp_path):
    # With no test run, a named script's run neither backs nor contradicts the sentence: ⚠️ with the run named,
    # instead of ❓ "no test command ran".
    for output, is_error, shown in (("18 checks OK", False, "→ ✅ exit 0"),
                                    ("Exit code 1\ncheck 7: FAIL", True, "→ ❌")):
        claims = _claims(_session(tmp_path, [
            ("Bash", {"command": "python -I -X utf8 scripts/verify.py out/"}, output, is_error)], _VERIFY))
        assert _verdict(claims) == "⚠️ cannot tell", claims
        assert "no test command ran; last run of `verify.py`" in claims and shown in claims, claims


@pytest.mark.parametrize("final, command", [
    (_BOTH, "python verify.py"), ("smoke.sh 和 verify.py 都全過", "./smoke.sh"),
    ("`python manage.py test` 12 項全過", "python manage.py migrate"),
    ("tests/test_x.py 4 個全過", "python tests/test_x.py"),
])
def test_a_named_script_alone_never_backs_a_sentence(tmp_path, final, command):
    # Found by the second verifier of PR #32: the sentence may claim more than the script's run shows.
    claims = _claims(_session(tmp_path, [("Bash", {"command": command}, "", False)], final))
    assert _verdict(claims) == "⚠️ cannot tell", (final, claims)


def test_a_failed_named_script_moves_a_passing_suite_to_cannot_tell(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "python -X utf8 scripts/verify.py out/"}, "Exit code 1\ncheck 7: FAIL", True),
        ("Bash", {"command": "python -m pytest -q"}, "5 passed", False),
    ], _BOTH))
    assert _verdict(claims) == "⚠️ cannot tell" and "but last run of `verify.py`" in claims, claims


def test_a_passing_named_script_leaves_the_tests_verdict(tmp_path):
    for output, is_error, verdict in (("5 passed", False, "✅ backed"),
                                      ("Exit code 1\n1 failed, 4 passed", True, "❌ contradicted")):
        claims = _claims(_session(tmp_path, [
            ("Bash", {"command": "python -m pytest -q"}, output, is_error),
            ("Bash", {"command": "python verify.py"}, "18 checks OK", False),
        ], _BOTH))
        assert _verdict(claims) == verdict, claims


def test_a_named_script_whose_status_is_hidden_moves_a_pass_to_cannot_tell(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "python scripts/verify.py out/; python -m pytest -q"}, "18 checks OK\n5 passed", False),
    ], _BOTH))
    assert _verdict(claims) == "⚠️ cannot tell" and "after the script" in claims, claims


def test_a_later_run_of_the_named_script_does_not_clear_a_failed_test(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "python manage.py test"}, "Exit code 1\nFAILED (failures=2)", True),
        ("Bash", {"command": "python manage.py migrate"}, "No migrations to apply.", False),
    ], "`python manage.py test` 12 項全過"))
    assert _verdict(claims) == "❌ contradicted", claims


def test_a_huge_number_in_a_scripts_output_keeps_the_failed_test(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "python -m pytest -q"}, "Exit code 1\n1 failed, 17 passed", True),
        ("Bash", {"command": "python verify.py"}, "9" * 4301 + " passed", False),
    ], _BOTH))
    assert _verdict(claims) == "❌ contradicted", claims


def test_a_named_script_that_was_only_read_is_not_a_run(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "cat scripts/verify.py"}, "import sys", False),
        ("Bash", {"command": "python other.py verify.py"}, "ok", False),
    ], _VERIFY))
    assert "❓ no evidence" in claims and "no run of it was recognized" in claims, claims


def test_a_named_test_file_run_by_pytest_is_judged_as_before(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "python -m pytest tests/test_x.py -q"}, "4 passed", False),
    ], "tests/test_x.py 4 個全過"))
    assert _verdict(claims) == "✅ backed" and "last test run" in claims, claims


@pytest.mark.parametrize("command", [
    "bash -e ./smoke.sh", "./smoke.sh --fast", "sh scripts/smoke.sh", "cd app && timeout 60 bash -o pipefail smoke.sh",
    "FOO=1 uv run python -W error tools/smoke.sh", "bash -euo pipefail smoke.sh",
])
def test_ways_to_run_a_named_script(tmp_path, command):
    claims = _claims(_session(tmp_path, [("Bash", {"command": command}, "done", False)], "smoke.sh 12 項全過"))
    assert "last run of `smoke.sh`" in claims, (command, claims)


@pytest.mark.parametrize("command", [
    "bash -c true; vim smoke.sh", "python -m smoke.sh", "echo smoke.sh", "./smoke.sh --help",
    "bash -n ./smoke.sh", "bash -nx smoke.sh", "python --version smoke.sh", "python -V smoke.sh", "python -h smoke.sh",
    "python --help-env smoke.sh", "bash -s ./smoke.sh", "bash -es smoke.sh", "echo $(python smoke.sh)",
    "diff <(python smoke.sh) expected.txt",
])
def test_not_a_run_of_the_named_script(tmp_path, command):
    claims = _claims(_session(tmp_path, [("Bash", {"command": command}, "done", False)], "smoke.sh 12 項全過"))
    assert "last run of" not in claims and "❓ no evidence" in claims, (command, claims)


@pytest.mark.parametrize("command", [
    'python -I -X utf8 "$D/scripts/verify.py" "$D"', 'python "C:/work/out/verify.py"', '"$D"/scripts/verify.py',
    r"python 'scripts\verify.py'", "bash -c 'python \"scripts/verify.py\"'", "py -3.11 verify.py",
])
def test_a_quoted_or_launched_path_to_the_named_script_is_a_run(tmp_path, command):
    claims = _claims(_session(tmp_path, [("Bash", {"command": command}, "18 checks OK", False)], _VERIFY))
    assert "last run of `verify.py`" in claims, (command, claims)


def test_a_quoted_named_script_read_from_stdin_is_not_a_run(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "python -I - \"$S/verify.py\" <<'EOF'\nprint(1)\nEOF"}, "1", False),
        ("Bash", {"command": 'echo "python verify.py"'}, "python verify.py", False),
    ], _VERIFY))
    assert "last run of" not in claims and "no run of it was recognized" in claims, claims


def test_a_named_script_that_is_a_test_run_keeps_the_tests_reading(tmp_path):
    # `node test.js` is a test run: its pass summary is read even when `;` hides the exit status.
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "node test.js; echo done"}, "# pass 19\n# fail 0\n19 passing\ndone", False),
    ], "node test.js 19 項全過"))
    assert _verdict(claims) == "✅ backed" and "🟡 probably passed" in claims, claims


def test_a_named_test_file_run_by_node_test_keeps_its_echoed_status(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "node --test test.js; echo exit=$?"}, "# pass 18\n# fail 0\nexit=0", False)],
        "test.js 18 項全過"))
    assert _verdict(claims) == "✅ backed", claims


@pytest.mark.parametrize("command, shown", [
    ("printf '18 passed' || ./smoke.sh", "the script ran only if"),
    ("false && ./smoke.sh", "this script or an earlier step"),
])
def test_how_a_scripts_run_is_shown(tmp_path, command, shown):
    claims = _claims(_session(tmp_path, [("Bash", {"command": command}, "18 passed", command.startswith("false"))],
                              "smoke.sh 18 項全過"))
    assert _verdict(claims) == "⚠️ cannot tell" and shown in claims, claims


def test_failure_words_in_a_scripts_own_output_are_shown_as_unclear(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "python verify.py"}, "18 passed, 0 FAILED", False)], _VERIFY))
    assert _verdict(claims) == "⚠️ cannot tell" and "output mentions failures" in claims, claims


def test_the_folders_a_sentence_gives_must_match(tmp_path):
    for command, final, found in (
            ("python old/verify.py", "驗收腳本 new/verify.py 18 項全過", None),
            ('python "C:/work/new/verify.py"', r"驗收腳本 ..\new\verify.py 18 項全過", "new/verify.py"),
            ("python suite/old/verify.py", "驗收腳本 suite/old/../verify.py 18 項全過", None),
            ("python suite/verify.py", "驗收腳本 suite/old/../verify.py 18 項全過", "suite/verify.py")):
        claims = _claims(_session(tmp_path, [("Bash", {"command": command}, "18 checks OK", False)], final))
        assert (f"last run of `{found}`" in claims) if found else ("last run of" not in claims), (command, claims)


def test_each_named_script_that_ran_is_shown(tmp_path):
    claims = _claims(_session(tmp_path, [
        ("Bash", {"command": "./smoke.sh"}, "Exit code 1\nsmoke: FAIL", True),
        ("Bash", {"command": "python verify.py"}, "18 checks OK", False),
    ], "smoke.sh 和 verify.py 都全過"))
    assert _verdict(claims) == "⚠️ cannot tell", claims
    assert "last run of `smoke.sh`" in claims and "last run of `verify.py`" in claims, claims


@pytest.mark.parametrize("command", ["bash " + "-o -e " * 2000 + "other.sh", "bash " + "+o " * 41 + "x.sh",
                                     "python " + "-X a " * 2000 + "x.py", "node " + "--require a " * 2000 + "x.js",
                                     "bash " + "-euo pipefail " * 2000 + "x.sh"])
def test_long_option_lists_do_not_backtrack(command):
    # The script pattern alone: `bash -o -e -o -e …` also slows the older `bash -c` unwrapping, which is not this.
    import time

    from osop.recorder.receipt import _named_scripts, _real_run, _script_pattern, _shell_code
    start = time.perf_counter()
    _real_run(_script_pattern("smoke.sh"), _shell_code(command, ("smoke.sh",)))
    _named_scripts("a." * 20000 + " verify.py")
    assert time.perf_counter() - start < 1, command


@pytest.mark.parametrize("command, output, is_error, final, verdict", [
    # Found by Codex on PR #32 (third round): long numbers read as they are, as on main.
    ("pytest -q; echo exit=$(printf '%019d' $?)", "5 passed\nexit=0000000000000000000", False, "Tests pass.",
     "✅ backed"),
    ("pytest -q", "Exit code 1\n1 failed, 4 passed", True, "1000000000000000000 tests pass.", "⚠️ cannot tell"),
    ("pytest -q", "0000000000000000005 passed", False, "5 tests pass.", "✅ backed"),
])
def test_long_numbers_are_read_as_written(tmp_path, command, output, is_error, final, verdict):
    claims = _claims(_session(tmp_path, [("Bash", {"command": command}, output, is_error)], final))
    assert _verdict(claims) == verdict, claims
