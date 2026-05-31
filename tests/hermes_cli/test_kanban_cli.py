"""Tests for the kanban CLI surface (hermes_cli.kanban)."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _create_profile(kanban_home: Path, name: str) -> None:
    (kanban_home / "profiles" / name).mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# Workspace flag parsing
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "value,expected",
    [
        ("scratch",              ("scratch", None)),
        ("worktree",              ("worktree", None)),
        ("worktree:/tmp/wt",       ("worktree", "/tmp/wt")),
        ("dir:/tmp/work",         ("dir", "/tmp/work")),
    ],
)
def test_parse_workspace_flag_valid(value, expected):
    assert kc._parse_workspace_flag(value) == expected


def test_parse_workspace_flag_expands_user():
    kind, path = kc._parse_workspace_flag("dir:~/vault")
    assert kind == "dir"
    assert path.endswith("/vault")
    assert not path.startswith("~")

    kind, path = kc._parse_workspace_flag("worktree:~/trees/t6-wire")
    assert kind == "worktree"
    assert path.endswith("/trees/t6-wire")
    assert not path.startswith("~")

@pytest.mark.parametrize("bad", ["cloud", "dir:", "worktree:", ""])
def test_parse_workspace_flag_rejects(bad):
    if not bad:
        # Empty -> defaults; not an error.
        assert kc._parse_workspace_flag(bad) == ("scratch", None)
        return
    with pytest.raises(argparse.ArgumentTypeError):
        kc._parse_workspace_flag(bad)


def test_parse_branch_flag_rejects_empty_and_option_like():
    assert kc._parse_branch_flag(None) is None
    assert kc._parse_branch_flag(" wt/t6-wire ") == "wt/t6-wire"
    with pytest.raises(argparse.ArgumentTypeError):
        kc._parse_branch_flag("   ")
    with pytest.raises(argparse.ArgumentTypeError):
        kc._parse_branch_flag("-bad")
    with pytest.raises(argparse.ArgumentTypeError):
        kc._parse_branch_flag("bad branch")


# ---------------------------------------------------------------------------
# run_slash smoke tests (end-to-end via the same entry both CLI and gateway use)
# ---------------------------------------------------------------------------

def test_run_slash_no_args_shows_usage(kanban_home):
    out = kc.run_slash("")
    assert "kanban" in out.lower()
    assert "create" in out.lower() or "subcommand" in out.lower() or "action" in out.lower()


def test_run_slash_create_and_list(kanban_home):
    out = kc.run_slash("create 'ship feature' --assignee alice")
    assert "Created" in out
    out = kc.run_slash("list")
    assert "ship feature" in out
    assert "alice" in out


def test_run_slash_create_worktree_path_and_branch(kanban_home, tmp_path):
    target = tmp_path / ".worktrees" / "t6-wire"
    target_arg = target.as_posix()
    out = kc.run_slash(
        f"create 'ship worktree' --workspace worktree:{target_arg} --branch wt/t6-wire"
    )
    assert "Created" in out

    with kb.connect() as conn:
        tasks = kb.list_tasks(conn)
    task = tasks[0]
    assert task.workspace_kind == "worktree"
    assert task.workspace_path == target_arg
    assert task.branch_name == "wt/t6-wire"


def test_run_slash_rejects_branch_without_worktree(kanban_home):
    out = kc.run_slash("create 'bad branch' --workspace scratch --branch wt/bad")
    assert "--branch is only valid with --workspace worktree" in out


def test_run_slash_create_with_parent_and_cascade(kanban_home):
    # Parent then child via --parent
    out1 = kc.run_slash("create 'parent' --assignee alice")
    # Extract the "t_xxxx" id from "Created t_xxxx (ready, ...)"
    import re
    m = re.search(r"(t_[a-f0-9]+)", out1)
    assert m
    p = m.group(1)
    out2 = kc.run_slash(f"create 'child' --assignee bob --parent {p}")
    assert "todo" in out2  # child starts as todo

    # Complete parent; list should promote child to ready
    kc.run_slash(f"complete {p}")
    # Explicit filter: child should now be ready (was todo before complete).
    ready_list = kc.run_slash("list --status ready")
    assert "child" in ready_list


def test_run_slash_show_includes_comments(kanban_home):
    out = kc.run_slash("create 'x'")
    import re
    tid = re.search(r"(t_[a-f0-9]+)", out).group(1)
    kc.run_slash(f"comment {tid} 'remember to include performance section'")
    show = kc.run_slash(f"show {tid}")
    assert "performance section" in show


def test_run_slash_comment_max_len_trims_long_body(kanban_home):
    out = kc.run_slash("create 'x'")
    import re
    tid = re.search(r"(t_[a-f0-9]+)", out).group(1)
    kc.run_slash(f"comment {tid} '{'x' * 30}' --max-len 20")
    show = kc.run_slash(f"show {tid}")
    assert "trimmed to 20 chars by --max-len" in show
    assert "x" * 30 not in show


def test_run_slash_block_unblock_cycle(kanban_home):
    out = kc.run_slash("create 'x' --assignee alice")
    import re
    tid = re.search(r"(t_[a-f0-9]+)", out).group(1)
    # Claim first so block() finds it running
    kc.run_slash(f"claim {tid}")
    assert "Blocked" in kc.run_slash(f"block {tid} 'need decision'")
    assert "Unblocked" in kc.run_slash(f"unblock {tid}")


def test_run_slash_json_output(kanban_home):
    out = kc.run_slash("create 'jsontask' --assignee alice --json")
    payload = json.loads(out)
    assert payload["title"] == "jsontask"
    assert payload["assignee"] == "alice"
    assert payload["status"] == "ready"


def test_run_slash_digest_summarizes_board_status(kanban_home):
    import re

    done_out = kc.run_slash("create 'ship digest docs' --assignee alice")
    done_id = re.search(r"(t_[a-f0-9]+)", done_out).group(1)
    kc.run_slash(f"complete {done_id} --summary 'docs shipped'")

    blocked_out = kc.run_slash("create 'choose model lane' --assignee planner")
    blocked_id = re.search(r"(t_[a-f0-9]+)", blocked_out).group(1)
    kc.run_slash(f"claim {blocked_id}")
    kc.run_slash(f"block {blocked_id} 'decision needed: use codex or claude?'")

    running_out = kc.run_slash("create 'worker still running' --assignee builder")
    running_id = re.search(r"(t_[a-f0-9]+)", running_out).group(1)
    kc.run_slash(f"claim {running_id}")

    kc.run_slash("create 'next ready task' --assignee reviewer")

    out = kc.run_slash("digest --since 24h")

    assert "## Kanban digest" in out
    assert "Done since 24h: 1" in out
    assert "✓ ship digest docs" in out
    assert "Blocked: 1" in out
    assert "⊘ choose model lane" in out
    assert "Running: 1" in out
    assert "● worker still running" in out
    assert "Decision-needed: 1" in out
    assert "Suggested next tasks: 1" in out
    assert "▶ next ready task" in out


def test_run_slash_digest_json_counts_and_since_filter(kanban_home):
    import re
    import time

    recent_out = kc.run_slash("create 'recently done' --assignee alice")
    recent_id = re.search(r"(t_[a-f0-9]+)", recent_out).group(1)
    kc.run_slash(f"complete {recent_id}")

    old_out = kc.run_slash("create 'old done' --assignee alice")
    old_id = re.search(r"(t_[a-f0-9]+)", old_out).group(1)
    kc.run_slash(f"complete {old_id}")
    old_ts = int(time.time()) - 3 * 86400
    with kb.connect() as conn:
        conn.execute("UPDATE tasks SET completed_at=? WHERE id=?", (old_ts, old_id))
        conn.execute(
            "UPDATE task_runs SET ended_at=? WHERE task_id=?",
            (old_ts, old_id),
        )
        conn.commit()

    payload = json.loads(kc.run_slash("digest --since 24h --json"))

    assert payload["since"] == "24h"
    assert payload["counts"]["done_since"] == 1
    assert [t["title"] for t in payload["done_since"]] == ["recently done"]


def test_run_slash_review_creates_background_review_card(kanban_home, tmp_path):
    src = tmp_path / "repo"
    src.mkdir()
    out = kc.run_slash(
        f"create 'review-required: shipped feature' --assignee worker "
        f"--body 'review-required handoff with tests' --workspace dir:{src} --json"
    )
    original_id = json.loads(out)["id"]

    review_out = kc.run_slash(
        f"review {original_id} --assignee verifier --json"
    )
    payload = json.loads(review_out)

    assert payload["target_task_id"] == original_id
    review = payload["review_task"]
    assert review["title"] == f"Review {original_id}: review-required: shipped feature"
    assert review["assignee"] == "verifier"
    assert review["status"] == "ready"
    assert review["workspace_kind"] == "dir"
    assert review["workspace_path"] == str(src)
    assert review["skills"] == ["requesting-code-review"]
    assert "Do not trust the worker handoff blindly" in review["body"]
    assert "## Result" in review["body"]
    assert "safe marking of the original task done" in review["body"]

    show = kc.run_slash(f"show {original_id}")
    assert f"background review task created: {review['id']}" in show


def test_run_slash_review_is_idempotent_by_default(kanban_home):
    out = kc.run_slash("create 'needs review' --assignee worker --json")
    original_id = json.loads(out)["id"]

    first = json.loads(kc.run_slash(f"review {original_id} --assignee verifier --json"))
    second = json.loads(kc.run_slash(f"review {original_id} --assignee verifier --json"))

    assert second["review_task"]["id"] == first["review_task"]["id"]
    with kb.connect() as conn:
        tasks = [t for t in kb.list_tasks(conn) if t.title.startswith(f"Review {original_id}:")]
    assert len(tasks) == 1


def test_review_required_block_auto_creates_reviewer_and_copies_subscriber(kanban_home, tmp_path):
    _create_profile(kanban_home, "reviewer")
    src = tmp_path / "repo"
    src.mkdir()
    with kb.connect() as conn:
        original_id = kb.create_task(
            conn,
            title="ship feature",
            assignee="builder",
            workspace_kind="dir",
            workspace_path=str(src),
        )
        kb.add_notify_sub(
            conn,
            task_id=original_id,
            platform="telegram",
            chat_id="123",
            thread_id="7",
            user_id="u1",
            notifier_profile="default",
        )
        assert kb.block_task(conn, original_id, reason="review-required: tests pass")

        reviews = [
            t for t in kb.list_tasks(conn)
            if t.idempotency_key == f"kanban-review:{original_id}:1"
        ]
        assert len(reviews) == 1
        review = reviews[0]
        assert review.assignee == "reviewer"
        assert review.status == "ready"
        assert review.workspace_kind == "dir"
        assert review.workspace_path == str(src)
        assert review.skills == ["requesting-code-review"]
        assert "Do not trust the worker handoff blindly" in (review.body or "")
        assert kb.list_notify_subs(conn, review.id)[0]["chat_id"] == "123"


def test_review_required_block_auto_review_is_idempotent(kanban_home):
    _create_profile(kanban_home, "reviewer")
    with kb.connect() as conn:
        original_id = kb.create_task(conn, title="ship once", assignee="builder")
        assert kb.block_task(conn, original_id, reason="review-required: ready")
        assert kb.unblock_task(conn, original_id)
        assert kb.block_task(conn, original_id, reason="review-required: ready")

        reviews = [
            t for t in kb.list_tasks(conn)
            if (t.idempotency_key or "").startswith(f"kanban-review:{original_id}:")
        ]
        assert len(reviews) == 1


def test_non_review_block_does_not_create_reviewer(kanban_home):
    with kb.connect() as conn:
        original_id = kb.create_task(conn, title="needs human", assignee="builder")
        assert kb.block_task(conn, original_id, reason="need product decision")

        assert not [
            t for t in kb.list_tasks(conn)
            if (t.idempotency_key or "").startswith(f"kanban-review:{original_id}:")
        ]


def test_rejected_review_creates_followup_fix_for_original_assignee(kanban_home):
    _create_profile(kanban_home, "builder")
    _create_profile(kanban_home, "reviewer")
    with kb.connect() as conn:
        original_id = kb.create_task(conn, title="bug fix", assignee="builder")
        assert kb.block_task(conn, original_id, reason="review-required: handoff")
        review = next(
            t for t in kb.list_tasks(conn)
            if (t.idempotency_key or "").startswith(f"kanban-review:{original_id}:")
        )

        assert kb.complete_task(
            conn,
            review.id,
            summary="Review rejected: focused test still fails",
            metadata={"approved": False, "requested_changes": "Fix the failing edge-case test."},
        )

        fixes = [
            t for t in kb.list_tasks(conn)
            if t.idempotency_key == f"kanban-fix:{original_id}:{review.id}"
        ]
        assert len(fixes) == 1
        fix = fixes[0]
        assert fix.assignee == "builder"
        assert fix.status == "ready"
        assert "Fix the failing edge-case test" in (fix.body or "")
        parents = conn.execute(
            "SELECT parent_id FROM task_links WHERE child_id = ?", (fix.id,)
        ).fetchall()
        assert [p["parent_id"] for p in parents] == [review.id]


def test_approved_review_marks_original_done(kanban_home):
    _create_profile(kanban_home, "reviewer")
    with kb.connect() as conn:
        original_id = kb.create_task(conn, title="approved change", assignee="builder")
        assert kb.block_task(conn, original_id, reason="review-required: handoff")
        review = next(
            t for t in kb.list_tasks(conn)
            if (t.idempotency_key or "").startswith(f"kanban-review:{original_id}:")
        )

        assert kb.complete_task(
            conn,
            review.id,
            summary="Review approved: tests and smoke pass",
            metadata={"approved": True, "evidence": "pytest tests/foo.py -q"},
        )

        original = kb.get_task(conn, original_id)
        assert original is not None
        assert original.status == "done"
        assert "Approved by independent review" in (kb.latest_summary(conn, original_id) or "")


def test_nested_reject_fix_reject_fix_approve_marks_root_original_done(kanban_home):
    _create_profile(kanban_home, "builder")
    _create_profile(kanban_home, "reviewer")
    with kb.connect() as conn:
        original_id = kb.create_task(conn, title="nested fix", assignee="builder")
        assert kb.block_task(conn, original_id, reason="review-required: handoff")
        review1 = next(
            t for t in kb.list_tasks(conn)
            if (t.idempotency_key or "").startswith(f"kanban-review:{original_id}:")
        )
        assert kb.complete_task(
            conn,
            review1.id,
            summary="Review rejected: first issue",
            metadata={"approved": False, "requested_changes": "fix first issue"},
        )
        fix1 = next(
            t for t in kb.list_tasks(conn)
            if t.idempotency_key == f"kanban-fix:{original_id}:{review1.id}"
        )

        assert kb.block_task(conn, fix1.id, reason="review-required: fix1 ready")
        review2 = next(
            t for t in kb.list_tasks(conn)
            if (t.idempotency_key or "").startswith(f"kanban-review:{fix1.id}:")
        )
        assert kb.complete_task(
            conn,
            review2.id,
            summary="Review rejected: second issue",
            metadata={"approved": False, "requested_changes": "fix second issue"},
        )
        fix2 = next(
            t for t in kb.list_tasks(conn)
            if t.idempotency_key == f"kanban-fix:{original_id}:{review2.id}"
        )

        assert kb.block_task(conn, fix2.id, reason="review-required: fix2 ready")
        review3 = next(
            t for t in kb.list_tasks(conn)
            if (t.idempotency_key or "").startswith(f"kanban-review:{fix2.id}:")
        )
        assert kb.complete_task(
            conn,
            review3.id,
            summary="Review approved: now ok",
            metadata={"approved": True},
        )

        original = kb.get_task(conn, original_id)
        assert original is not None
        assert original.status == "done"
        saved_fix1 = kb.get_task(conn, fix1.id)
        saved_fix2 = kb.get_task(conn, fix2.id)
        assert saved_fix1 is not None
        assert saved_fix2 is not None
        assert saved_fix1.status == "done"
        assert saved_fix2.status == "done"


def test_nested_reject_fix_loop_stops_at_root_chain_max_cycles(kanban_home, monkeypatch):
    monkeypatch.setattr(kb, "_AUTO_REVIEW_MAX_CYCLES", 3)
    _create_profile(kanban_home, "builder")
    _create_profile(kanban_home, "reviewer")
    with kb.connect() as conn:
        original_id = kb.create_task(conn, title="loop cap", assignee="builder")
        current_id = original_id
        reviews = []
        fixes = []

        for cycle in range(1, 4):
            assert kb.block_task(conn, current_id, reason=f"review-required: cycle {cycle}")
            review = next(
                t for t in kb.list_tasks(conn)
                if (t.idempotency_key or "").startswith(f"kanban-review:{current_id}:")
            )
            reviews.append(review)
            assert kb.complete_task(
                conn,
                review.id,
                summary=f"Review rejected: cycle {cycle}",
                metadata={"approved": False, "requested_changes": f"fix cycle {cycle}"},
            )
            matching_fixes = [
                t for t in kb.list_tasks(conn)
                if t.idempotency_key == f"kanban-fix:{original_id}:{review.id}"
            ]
            if cycle < 3:
                assert len(matching_fixes) == 1
                fixes.append(matching_fixes[0])
                current_id = matching_fixes[0].id
            else:
                assert matching_fixes == []

        all_tasks = kb.list_tasks(conn)
        assert len([
            t for t in all_tasks
            if (t.idempotency_key or "").startswith("kanban-review:")
        ]) == 3
        assert len([
            t for t in all_tasks
            if (t.idempotency_key or "").startswith(f"kanban-fix:{original_id}:")
        ]) == 2
        root_comments = [c.body for c in kb.list_comments(conn, original_id)]
        last_target_comments = [c.body for c in kb.list_comments(conn, current_id)]
        comments = "\n".join(str(body or "") for body in root_comments + last_target_comments)
        assert "auto review/fix loop stopped after 3 cycles" in comments
        assert "human review required" in comments


def test_review_required_block_with_missing_reviewer_profile_comments_config_error(kanban_home):
    with kb.connect() as conn:
        original_id = kb.create_task(conn, title="missing reviewer", assignee="builder")
        assert kb.block_task(conn, original_id, reason="review-required: handoff")

        reviews = [
            t for t in kb.list_tasks(conn)
            if (t.idempotency_key or "").startswith(f"kanban-review:{original_id}:")
        ]
        assert reviews == []
        comments = [c.body for c in kb.list_comments(conn, original_id)]
        assert any("configuration error" in (body or "").lower() for body in comments)
        assert any("reviewer" in (body or "") for body in comments)


def test_rejected_review_with_unknown_original_assignee_comments_config_error(kanban_home):
    _create_profile(kanban_home, "reviewer")
    with kb.connect() as conn:
        original_id = kb.create_task(conn, title="unknown worker", assignee="worker")
        assert kb.block_task(conn, original_id, reason="review-required: handoff")
        review = next(
            t for t in kb.list_tasks(conn)
            if (t.idempotency_key or "").startswith(f"kanban-review:{original_id}:")
        )
        assert kb.complete_task(
            conn,
            review.id,
            summary="Review rejected: needs fix",
            metadata={"approved": False, "requested_changes": "fix it"},
        )

        fixes = [
            t for t in kb.list_tasks(conn)
            if (t.idempotency_key or "").startswith(f"kanban-fix:{original_id}:")
        ]
        assert fixes == []
        comments = [c.body for c in kb.list_comments(conn, original_id)]
        assert any("configuration error" in (body or "").lower() for body in comments)
        assert any("worker" in (body or "") for body in comments)


def test_run_slash_dispatch_dry_run_counts(kanban_home):
    kc.run_slash("create 'a' --assignee alice")
    kc.run_slash("create 'b' --assignee bob")
    out = kc.run_slash("dispatch --dry-run")
    assert "Spawned:" in out


def test_run_slash_context_output_format(kanban_home):
    out = kc.run_slash("create 'tech spec' --assignee alice --body 'write an RFC'")
    import re
    tid = re.search(r"(t_[a-f0-9]+)", out).group(1)
    kc.run_slash(f"comment {tid} 'remember to include performance section'")
    ctx = kc.run_slash(f"context {tid}")
    assert "tech spec" in ctx
    assert "write an RFC" in ctx
    assert "performance section" in ctx


def test_run_slash_tenant_filter(kanban_home):
    kc.run_slash("create 'biz-a task' --tenant biz-a --assignee alice")
    kc.run_slash("create 'biz-b task' --tenant biz-b --assignee alice")
    a = kc.run_slash("list --tenant biz-a")
    b = kc.run_slash("list --tenant biz-b")
    assert "biz-a task" in a and "biz-b task" not in a
    assert "biz-b task" in b and "biz-a task" not in b


def test_run_slash_session_filter(kanban_home):
    """`hermes kanban list --session <id>` filters by the originating
    chat session id stamped on tasks created from inside an ACP loop."""
    from hermes_cli import kanban_db as kb
    with kb.connect() as conn:
        kb.create_task(
            conn, title="from sess-1 a", assignee="alice", session_id="sess-1"
        )
        kb.create_task(
            conn, title="from sess-1 b", assignee="alice", session_id="sess-1"
        )
        kb.create_task(
            conn, title="from sess-2", assignee="alice", session_id="sess-2"
        )
        kb.create_task(conn, title="cli only", assignee="alice")
    out_1 = kc.run_slash("list --session sess-1")
    out_2 = kc.run_slash("list --session sess-2")
    assert "from sess-1 a" in out_1
    assert "from sess-1 b" in out_1
    assert "from sess-2" not in out_1
    assert "cli only" not in out_1
    assert "from sess-2" in out_2
    assert "from sess-1 a" not in out_2


def test_kanban_list_json_includes_session_id(kanban_home):
    """JSON output exposes `session_id` so external clients (Scarf, web
    dashboards) don't need a side query to filter by chat session."""
    from hermes_cli import kanban_db as kb
    with kb.connect() as conn:
        kb.create_task(
            conn, title="acp task", assignee="alice", session_id="acp-x"
        )
    raw = kc.run_slash("list --json")
    payload = json.loads(raw)
    assert any(
        row.get("title") == "acp task"
        and row.get("session_id") == "acp-x"
        for row in payload
    )


def test_run_slash_usage_error_returns_message(kanban_home):
    # Missing required argument for create
    out = kc.run_slash("create")
    assert "usage" in out.lower() or "error" in out.lower()


def test_run_slash_assign_reassigns(kanban_home):
    out = kc.run_slash("create 'x' --assignee alice")
    import re
    tid = re.search(r"(t_[a-f0-9]+)", out).group(1)
    assert "Assigned" in kc.run_slash(f"assign {tid} bob")
    show = kc.run_slash(f"show {tid}")
    assert "bob" in show


def test_run_slash_link_unlink(kanban_home):
    a = kc.run_slash("create 'a'")
    b = kc.run_slash("create 'b'")
    import re
    ta = re.search(r"(t_[a-f0-9]+)", a).group(1)
    tb = re.search(r"(t_[a-f0-9]+)", b).group(1)
    assert "Linked" in kc.run_slash(f"link {ta} {tb}")
    # After link, b is todo
    show = kc.run_slash(f"show {tb}")
    assert "todo" in show
    assert "Unlinked" in kc.run_slash(f"unlink {ta} {tb}")


# ---------------------------------------------------------------------------
# Integration with the COMMAND_REGISTRY
# ---------------------------------------------------------------------------

def test_kanban_is_resolvable():
    from hermes_cli.commands import resolve_command

    cmd = resolve_command("kanban")
    assert cmd is not None
    assert cmd.name == "kanban"


def test_kanban_bypasses_active_session_guard():
    from hermes_cli.commands import should_bypass_active_session

    assert should_bypass_active_session("kanban")


def test_kanban_in_autocomplete_table():
    from hermes_cli.commands import COMMANDS, SUBCOMMANDS

    assert "/kanban" in COMMANDS
    subs = SUBCOMMANDS.get("/kanban") or []
    assert "create" in subs
    assert "dispatch" in subs


def test_kanban_autocomplete_includes_live_subcommands():
    from prompt_toolkit.document import Document

    from hermes_cli.commands import SlashCommandCompleter

    completer = SlashCommandCompleter()
    doc = Document("/kanban sp", cursor_position=len("/kanban sp"))
    texts = {c.text for c in completer.get_completions(doc, None)}

    assert "specify" in texts

    doc = Document("/kanban re", cursor_position=len("/kanban re"))
    texts = {c.text for c in completer.get_completions(doc, None)}

    assert "reclaim" in texts
    assert "reassign" in texts


def test_kanban_not_gateway_only():
    # kanban is available in BOTH CLI and gateway surfaces.
    from hermes_cli.commands import COMMAND_REGISTRY

    cmd = next(c for c in COMMAND_REGISTRY if c.name == "kanban")
    assert not cmd.cli_only
    assert not cmd.gateway_only


# ---------------------------------------------------------------------------
# reclaim + reassign CLI smoke tests
# ---------------------------------------------------------------------------

def test_run_slash_reclaim_running_task(kanban_home):
    import re
    import time
    import secrets
    from hermes_cli import kanban_db as kb

    out1 = kc.run_slash("create 'stuck worker task' --assignee broken-model")
    m = re.search(r"(t_[a-f0-9]+)", out1)
    assert m
    tid = m.group(1)

    # Simulate a running claim outside TTL.
    conn = kb.connect()
    try:
        lock = secrets.token_hex(4)
        conn.execute(
            "UPDATE tasks SET status='running', claim_lock=?, claim_expires=?, "
            "worker_pid=? WHERE id=?",
            (lock, int(time.time()) + 3600, 4242, tid),
        )
        conn.execute(
            "INSERT INTO task_runs (task_id, status, claim_lock, claim_expires, "
            "worker_pid, started_at) VALUES (?, 'running', ?, ?, ?, ?)",
            (tid, lock, int(time.time()) + 3600, 4242, int(time.time())),
        )
        rid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute("UPDATE tasks SET current_run_id=? WHERE id=?", (rid, tid))
        conn.commit()
    finally:
        conn.close()

    out = kc.run_slash(f"reclaim {tid} --reason 'test'")
    assert "Reclaimed" in out, out
    # Status back to ready.
    out2 = kc.run_slash(f"show {tid}")
    assert "ready" in out2.lower()


def test_run_slash_reassign_with_reclaim_flag(kanban_home):
    import re
    import time
    import secrets
    from hermes_cli import kanban_db as kb

    out1 = kc.run_slash("create 'switch model' --assignee orig")
    m = re.search(r"(t_[a-f0-9]+)", out1)
    tid = m.group(1)

    # Simulate a running claim.
    conn = kb.connect()
    try:
        lock = secrets.token_hex(4)
        conn.execute(
            "UPDATE tasks SET status='running', claim_lock=?, claim_expires=?, "
            "worker_pid=? WHERE id=?",
            (lock, int(time.time()) + 3600, 4242, tid),
        )
        conn.execute(
            "INSERT INTO task_runs (task_id, status, claim_lock, claim_expires, "
            "worker_pid, started_at) VALUES (?, 'running', ?, ?, ?, ?)",
            (tid, lock, int(time.time()) + 3600, 4242, int(time.time())),
        )
        rid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute("UPDATE tasks SET current_run_id=? WHERE id=?", (rid, tid))
        conn.commit()
    finally:
        conn.close()

    out = kc.run_slash(f"reassign {tid} newbie --reclaim --reason 'switch'")
    assert "Reassigned" in out, out
    out2 = kc.run_slash(f"show {tid}")
    assert "newbie" in out2


# ---------------------------------------------------------------------------
# /kanban specify — slash surface (same entry point CLI + gateway use)
# ---------------------------------------------------------------------------

def test_run_slash_specify_end_to_end(kanban_home, monkeypatch):
    """The /kanban specify slash command routes through run_slash, which
    both the interactive CLI and every gateway platform use. This test
    covers both surfaces."""
    from unittest.mock import MagicMock

    # Create a triage task via the same slash surface.
    create_out = kc.run_slash("create 'rough idea' --triage")
    import re
    m = re.search(r"(t_[a-f0-9]+)", create_out)
    assert m, f"no task id in: {create_out!r}"
    tid = m.group(1)

    # Mock the auxiliary client so we don't hit a real provider.
    resp = MagicMock()
    resp.choices = [MagicMock()]
    resp.choices[0].message.content = (
        '{"title": "Spec: rough idea", "body": "**Goal**\\nShip it."}'
    )
    fake_client = MagicMock()
    fake_client.chat.completions.create = MagicMock(return_value=resp)
    monkeypatch.setattr(
        "agent.auxiliary_client.get_text_auxiliary_client",
        lambda *a, **kw: (fake_client, "test-model"),
    )

    # Specify via slash.
    out = kc.run_slash(f"specify {tid}")
    assert "Specified" in out
    assert tid in out

    # Task is promoted and retitled.
    with kb.connect() as conn:
        task = kb.get_task(conn, tid)
    assert task.status in {"todo", "ready"}
    assert task.title == "Spec: rough idea"


def test_run_slash_specify_help_is_reachable(kanban_home):
    """`-h`/`--help` on a subcommand returns the actual help text — see
    issue #21794. argparse writes help to stdout and exits 0; run_slash
    must capture both streams and treat exit 0 as success, not error."""
    out = kc.run_slash("specify --help")
    assert "specify" in out.lower()
    # Help dump should NOT come back wrapped as a usage error.
    assert not out.startswith("⚠")


# ---------------------------------------------------------------------------
# /kanban help / no-args / unknown-action UX (issue #21794)
# ---------------------------------------------------------------------------

def test_run_slash_bare_returns_curated_help(kanban_home):
    """Bare `/kanban` returns the curated short-help block — not a 5KB
    argparse usage dump."""
    out = kc.run_slash("")
    assert "/kanban" in out
    assert "list" in out
    assert "show" in out
    # Sanity: should be a chat-friendly size, not the raw usage tree.
    assert len(out) < 2000
    # Shouldn't surface argparse's usage-error sentinel.
    assert "usage error" not in out.lower()


@pytest.mark.parametrize("alias", ["help", "--help", "-h", "?"])
def test_run_slash_help_aliases_match_bare(kanban_home, alias):
    """Every documented help alias produces the same curated output."""
    bare = kc.run_slash("")
    out = kc.run_slash(alias)
    assert out == bare


def test_run_slash_subcommand_help_returns_help_text(kanban_home):
    """`/kanban show -h` returns the actual subcommand help, not a
    fake `(usage error: 0)` sentinel."""
    out = kc.run_slash("show -h")
    assert "task_id" in out
    assert "/kanban show" in out
    assert not out.startswith("⚠")


def test_run_slash_unknown_action_friendly_error(kanban_home):
    """Unknown subcommand surfaces a single-line usage error prefixed
    with our marker — no `(usage error: 2)` wrapping, no doubled
    `kanban kanban` prog string."""
    out = kc.run_slash("frobnicate")
    assert "/kanban" in out
    assert "frobnicate" in out
    assert "/kanban-wrap" not in out
    assert "/kanban kanban" not in out
    assert "(usage error: " not in out


def test_run_slash_missing_required_arg_friendly_error(kanban_home):
    """Missing positional argument shows the subcommand-scoped usage
    line, not the top-level kanban tree."""
    out = kc.run_slash("show")
    assert "/kanban show" in out
    assert "task_id" in out


def test_run_slash_board_override_restores_prior_env(kanban_home, monkeypatch):
    kb.create_board("alpha")
    kb.create_board("beta")
    monkeypatch.setenv("HERMES_KANBAN_BOARD", "beta")

    kc.run_slash("--board alpha list")

    assert os.environ.get("HERMES_KANBAN_BOARD") == "beta"


def test_run_slash_board_override_does_not_change_boards_show_current(kanban_home):
    kb.create_board("alpha")
    kb.create_board("beta")
    kb.set_current_board("alpha")

    out = kc.run_slash("--board beta boards show")

    assert "Current board: alpha" in out
