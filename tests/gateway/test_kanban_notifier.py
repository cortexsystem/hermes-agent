import asyncio
from pathlib import Path


from gateway.config import Platform
from gateway.run import GatewayRunner
from hermes_cli import kanban_db as kb


class RecordingAdapter:
    def __init__(self):
        self.sent = []

    async def send(self, chat_id, text, metadata=None):
        self.sent.append({"chat_id": chat_id, "text": text, "metadata": metadata or {}})


class DisconnectedAdapters(dict):
    """Expose a platform during collection, then simulate disconnect on get()."""

    def get(self, key, default=None):
        return None


async def _run_one_notifier_tick(monkeypatch, runner):
    real_sleep = asyncio.sleep

    async def fake_sleep(delay):
        if delay == 5:
            return None
        runner._running = False
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    await runner._kanban_notifier_watcher(interval=1)


def _make_runner(adapter):
    runner = GatewayRunner.__new__(GatewayRunner)
    runner._running = True
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner._kanban_sub_fail_counts = {}
    return runner


def _create_completed_subscription(summary="done once"):
    conn = kb.connect()
    try:
        tid = kb.create_task(conn, title="notify once", assignee="worker")
        kb.add_notify_sub(conn, task_id=tid, platform="telegram", chat_id="chat-1")
        kb.complete_task(conn, tid, summary=summary)
        return tid
    finally:
        conn.close()


def _create_blocked_subscription(reason="review-required: needs human eyes"):
    conn = kb.connect()
    try:
        tid = kb.create_task(conn, title="blocked review", assignee="worker")
        kb.add_notify_sub(conn, task_id=tid, platform="telegram", chat_id="chat-1")
        kb.claim_task(conn, tid, ttl_seconds=60, claimer="test-lock")
        kb.block_task(conn, tid, reason=reason)
        return tid
    finally:
        conn.close()


def _unseen_terminal_events(tid):
    conn = kb.connect()
    try:
        _, events = kb.unseen_events_for_sub(
            conn,
            task_id=tid,
            platform="telegram",
            chat_id="chat-1",
            kinds=["completed", "blocked", "gave_up", "crashed", "timed_out"],
        )
        return events
    finally:
        conn.close()


def test_kanban_notifier_dedupes_board_slugs_pointing_to_same_db(tmp_path, monkeypatch):
    db_path = tmp_path / "shared-kanban.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
    kb.init_db()
    kb.write_board_metadata("alias-a", name="Alias A")
    kb.write_board_metadata("alias-b", name="Alias B")

    tid = _create_completed_subscription()

    adapter = RecordingAdapter()
    runner = _make_runner(adapter)

    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    assert len(adapter.sent) == 1
    assert "Kanban" in adapter.sent[0]["text"]
    assert tid in adapter.sent[0]["text"]


def test_kanban_notifier_claim_prevents_second_watcher_send(tmp_path, monkeypatch):
    db_path = tmp_path / "single-owner.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
    kb.init_db()

    tid = _create_completed_subscription()

    adapter1 = RecordingAdapter()
    adapter2 = RecordingAdapter()

    asyncio.run(_run_one_notifier_tick(monkeypatch, _make_runner(adapter1)))
    asyncio.run(_run_one_notifier_tick(monkeypatch, _make_runner(adapter2)))

    assert len(adapter1.sent) == 1
    assert adapter2.sent == []


def test_kanban_notifier_rewinds_claim_if_adapter_disconnects(tmp_path, monkeypatch):
    db_path = tmp_path / "adapter-disconnect.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
    kb.init_db()
    tid = _create_completed_subscription()

    runner = GatewayRunner.__new__(GatewayRunner)
    runner._running = True
    runner.adapters = DisconnectedAdapters({Platform.TELEGRAM: RecordingAdapter()})
    runner._kanban_sub_fail_counts = {}

    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    assert [ev.kind for ev in _unseen_terminal_events(tid)] == ["completed"]


def test_kanban_blocked_notifications_include_safe_telegram_actions(tmp_path, monkeypatch):
    db_path = tmp_path / "blocked-actions.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
    kb.init_db()
    tid = _create_blocked_subscription()

    adapter = RecordingAdapter()
    runner = _make_runner(adapter)

    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    assert len(adapter.sent) == 1
    keyboard = adapter.sent[0]["metadata"].get("telegram_inline_keyboard")
    assert [[button["text"] for button in row] for row in keyboard] == [
        ["Review & fix"],
        ["Details", "Approve"],
    ]
    assert all(
        button["callback_data"].startswith("kb:")
        and len(button["callback_data"].encode("utf-8")) <= 64
        for row in keyboard for button in row
    )
    payloads = list(runner._kanban_callback_tokens.values())
    conn = kb.connect()
    try:
        blocked_event = [ev for ev in kb.list_events(conn, tid) if ev.kind == "blocked"][-1]
    finally:
        conn.close()
    assert {payload["action"] for payload in payloads} == {"h", "v", "d"}
    assert all(payload["task_id"] == tid for payload in payloads)
    assert all(payload["chat_id"] == "chat-1" for payload in payloads)
    assert all(payload["blocked_event_id"] == blocked_event.id for payload in payloads)
    assert all(payload["blocked_run_id"] == blocked_event.run_id for payload in payloads)
    assert all(payload["blocked_reason"] == "review-required: needs human eyes" for payload in payloads)
    assert any(payload["action"] == "d" and payload["review_required"] for payload in payloads)


def test_kanban_blocked_review_required_auto_queues_review_when_enabled(tmp_path, monkeypatch):
    db_path = tmp_path / "blocked-auto-review.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
    monkeypatch.setenv("HERMES_KANBAN_AUTO_REVIEW_REQUIRED", "1")
    kb.init_db()
    tid = _create_blocked_subscription()

    adapter = RecordingAdapter()
    runner = _make_runner(adapter)

    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    assert len(adapter.sent) == 1
    text = adapter.sent[0]["text"]
    assert "review queued" in text.lower()
    assert tid in text
    keyboard = adapter.sent[0]["metadata"].get("telegram_inline_keyboard")
    assert [[button["text"] for button in row] for row in keyboard] == [["Details", "Approve"]]

    conn = kb.connect()
    try:
        tasks = kb.list_tasks(conn)
        review_tasks = [t for t in tasks if t.title.startswith(f"Review {tid}:")]
        assert len(review_tasks) == 1
        subs = kb.list_notify_subs(conn, review_tasks[0].id)
    finally:
        conn.close()
    assert len(subs) == 1
    assert subs[0]["platform"] == "telegram"
    assert subs[0]["chat_id"] == "chat-1"


def test_kanban_blocked_non_review_notifications_ask_for_input_not_review_loop(tmp_path, monkeypatch):
    db_path = tmp_path / "blocked-input-actions.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
    kb.init_db()
    _create_blocked_subscription(reason="needs API key")

    adapter = RecordingAdapter()
    runner = _make_runner(adapter)

    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    keyboard = adapter.sent[0]["metadata"].get("telegram_inline_keyboard")
    assert [[button["text"] for button in row] for row in keyboard] == [["Details", "Retry"]]


def test_kanban_completed_notifications_include_summary_and_archive_actions(tmp_path, monkeypatch):
    db_path = tmp_path / "completed-actions.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
    kb.init_db()
    tid = _create_completed_subscription()

    adapter = RecordingAdapter()
    runner = _make_runner(adapter)

    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    assert len(adapter.sent) == 1
    keyboard = adapter.sent[0]["metadata"].get("telegram_inline_keyboard")
    assert [[button["text"] for button in row] for row in keyboard] == [["Details", "Archive"]]
    assert all(
        button["callback_data"].startswith("kb:")
        and len(button["callback_data"].encode("utf-8")) <= 64
        for row in keyboard for button in row
    )
    payloads = list(runner._kanban_callback_tokens.values())
    assert {payload["action"] for payload in payloads} == {"s", "a"}
    assert all(payload["task_id"] == tid for payload in payloads)
    assert all(payload["chat_id"] == "chat-1" for payload in payloads)


def test_kanban_completed_notification_falls_back_when_event_summary_is_heading_only(tmp_path, monkeypatch):
    db_path = tmp_path / "completed-heading-only.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
    kb.init_db()
    tid = _create_completed_subscription(
        summary="""## Result
Fixed Telegram completion notifications so useful handoffs survive.

## Verification
pytest tests/gateway/test_kanban_notifier.py -q passed
"""
    )

    adapter = RecordingAdapter()
    runner = _make_runner(adapter)

    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    text = adapter.sent[0]["text"]
    assert "Summary: ## Result" not in text
    assert "\n## Result" not in text
    assert "Fixed Telegram completion notifications" in text
    assert "Verification: pytest tests/gateway/test_kanban_notifier.py -q passed" in text


def test_kanban_review_completion_notification_compacts_chain_title_and_keeps_result(tmp_path, monkeypatch):
    db_path = tmp_path / "completed-review-chain-title.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
    kb.init_db()
    conn = kb.connect()
    try:
        tid = kb.create_task(
            conn,
            title="Review t_569a15b1: FIX t_99d840f1: FIX t_4b933710: AUTO: fully autonomous review/fix loop after worker handoff",
            assignee="reviewer",
        )
        kb.add_notify_sub(conn, task_id=tid, platform="telegram", chat_id="chat-1")
        kb.complete_task(
            conn,
            tid,
            summary="""## Result
Approved. The chained fix is verified.

## Verification
- focused Kanban tests passed
""",
        )
    finally:
        conn.close()

    adapter = RecordingAdapter()
    runner = _make_runner(adapter)

    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    text = adapter.sent[0]["text"]
    assert f"Kanban {tid} done — Review t_569a15b1" in text
    assert "FIX t_99d840f1: FIX t_4b933710" not in text
    assert "fully autonomous review/fix loop after worker handoff" not in text
    assert "Result: Approved. The chained fix is verified." in text
    assert "Verification: - focused Kanban tests passed" in text



def test_kanban_completed_notification_skips_inline_heading_teaser_for_full_run_summary(tmp_path, monkeypatch):
    db_path = tmp_path / "completed-inline-heading-teaser.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
    kb.init_db()
    tid = _create_completed_subscription(
        summary="""Approved by follow-up fix review t_abc3a50f: ## Result
Approved. The autonomous review/fix loop is verified.

## Verification
- focused Kanban tests passed
"""
    )

    adapter = RecordingAdapter()
    runner = _make_runner(adapter)

    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    text = adapter.sent[0]["text"]
    assert "Approved by follow-up fix review t_abc3a50f: ## Result" not in text
    assert "Approved. The autonomous review/fix loop is verified." in text
    assert "Verification: - focused Kanban tests passed" in text



def test_kanban_completed_notification_keeps_multiline_markdown_mini_report(tmp_path, monkeypatch):
    db_path = tmp_path / "completed-mini-report.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
    kb.init_db()
    conn = kb.connect()
    try:
        tid = kb.create_task(conn, title="notify once", assignee="worker")
        kb.add_notify_sub(conn, task_id=tid, platform="telegram", chat_id="chat-1")
        # Simulate an event producer that already carries the full markdown
        # mini-report in the event payload: the notifier should not collapse it
        # to the first heading or first line.
        kb._append_event(
            conn,
            tid,
            "completed",
            {
                "summary": """## Result
Shipped useful Kanban completion notifications.

## Files changed
- gateway/run.py
- tests/gateway/test_kanban_notifier.py

## Verification
- targeted notifier tests pass
"""
            },
        )
    finally:
        conn.close()

    adapter = RecordingAdapter()
    runner = _make_runner(adapter)

    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    text = adapter.sent[0]["text"]
    assert "Summary: ## Result" not in text
    assert "Shipped useful Kanban completion notifications." in text
    assert "Files changed: - gateway/run.py" in text
    assert "tests/gateway/test_kanban_notifier.py" in text
    assert "Verification: - targeted notifier tests pass" in text


def test_kanban_db_path_is_test_isolated_from_real_home():
    hermes_home = Path(kb.kanban_home())
    production_db = Path.home() / ".hermes" / "kanban.db"
    assert kb.kanban_db_path().resolve() != production_db.resolve()

    conn = kb.connect()
    try:
        tid = kb.create_task(conn, title="x", assignee="worker")
        kb.add_notify_sub(conn, task_id=tid, platform="telegram", chat_id="chat-1")
    finally:
        conn.close()

    assert kb.kanban_db_path().resolve().is_relative_to(hermes_home.resolve())
    assert kb.kanban_db_path().resolve() != production_db.resolve()


class FailingAdapter:
    """Adapter whose send() always raises, simulating a transient send error."""

    def __init__(self):
        self.attempts = 0

    async def send(self, chat_id, text, metadata=None):
        self.attempts += 1
        raise RuntimeError("simulated send failure")


def test_kanban_notifier_rewinds_claim_on_send_exception(tmp_path, monkeypatch):
    """A raising adapter rewinds the claim so the next tick can retry.

    This is the second rewind path (distinct from the adapter-disconnect path
    in test_kanban_notifier_rewinds_claim_if_adapter_disconnects). Here the
    adapter is connected and the send call actually fires; the claim must
    still rewind so the event isn't lost when send() raises mid-tick.
    """
    db_path = tmp_path / "send-failure.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
    kb.init_db()
    tid = _create_completed_subscription()

    adapter = FailingAdapter()
    runner = _make_runner(adapter)

    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    # Send was attempted (so we exercised the failure path, not just the
    # disconnect path) and the claim was rewound — the unseen-events query
    # still returns the event for retry on the next tick.
    assert adapter.attempts >= 1, "send should have been attempted at least once"
    assert [ev.kind for ev in _unseen_terminal_events(tid)] == ["completed"]


def test_notifier_redelivers_same_kind_on_dispatch_cycle(tmp_path, monkeypatch):
    """A retry cycle (crashed → reclaimed → crashed) notifies the user twice.

    Before #21398 the notifier auto-unsubscribed on any terminal event kind
    (gave_up / crashed / timed_out), so the second crash in a respawn cycle
    silently dropped — the subscription was already gone. This test pins the
    new contract: subscription survives non-final terminal events; the
    cursor handles dedup.

    Two crashes ten seconds apart on the same task — both should land on
    the adapter.
    """
    db_path = tmp_path / "redeliver-cycle.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
    kb.init_db()

    conn = kb.connect()
    try:
        tid = kb.create_task(conn, title="cycle test", assignee="worker")
        kb.add_notify_sub(conn, task_id=tid, platform="telegram", chat_id="chat-1")
        # First crash — fired by the dispatcher when the worker PID dies.
        kb._append_event(conn, tid, kind="crashed")
    finally:
        conn.close()

    adapter = RecordingAdapter()
    runner = _make_runner(adapter)
    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    # First crash delivered.
    assert len(adapter.sent) == 1
    assert "crashed" in adapter.sent[0]["text"].lower()

    # Subscription survives — the cursor advanced past event #1, but the
    # row is still there.
    conn = kb.connect()
    try:
        subs = kb.list_notify_subs(conn, tid)
        assert len(subs) == 1, (
            "Subscription must survive a crashed event so a respawn-cycle "
            "second crash also notifies the user (issue #21398)."
        )

        # Second crash — same task, same dispatcher (or a respawn). Append
        # another event to simulate the dispatcher firing crashed a second
        # time during retry.
        kb._append_event(conn, tid, kind="crashed")
    finally:
        conn.close()

    # New tick: the second event has a fresh id past the cursor advance,
    # so it gets claimed and delivered.
    runner = _make_runner(adapter)
    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    assert len(adapter.sent) == 2, (
        f"Second crashed event should also notify; got {len(adapter.sent)} "
        f"deliveries (texts: {[d['text'] for d in adapter.sent]})"
    )
    assert "crashed" in adapter.sent[1]["text"].lower()
