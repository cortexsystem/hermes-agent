"""Tests for Telegram inline keyboard approval buttons."""

import json
import os
import sys
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# Ensure the repo root is importable
# ---------------------------------------------------------------------------
_repo = str(Path(__file__).resolve().parents[2])
if _repo not in sys.path:
    sys.path.insert(0, _repo)


# ---------------------------------------------------------------------------
# Minimal Telegram mock so TelegramAdapter can be imported
# ---------------------------------------------------------------------------
def _ensure_telegram_mock():
    """Wire up the minimal mocks required to import TelegramAdapter."""
    if "telegram" in sys.modules and hasattr(sys.modules["telegram"], "__file__"):
        return

    mod = MagicMock()
    mod.ext.ContextTypes.DEFAULT_TYPE = type(None)
    mod.constants.ParseMode.MARKDOWN = "Markdown"
    mod.constants.ParseMode.MARKDOWN_V2 = "MarkdownV2"
    mod.constants.ParseMode.HTML = "HTML"
    mod.constants.ChatType.PRIVATE = "private"
    mod.constants.ChatType.GROUP = "group"
    mod.constants.ChatType.SUPERGROUP = "supergroup"
    mod.constants.ChatType.CHANNEL = "channel"
    # Provide real exception classes so ``except (NetworkError, ...)`` in
    # connect() doesn't blow up under xdist when this mock leaks.
    mod.error.NetworkError = type("NetworkError", (OSError,), {})
    mod.error.TimedOut = type("TimedOut", (OSError,), {})
    mod.error.BadRequest = type("BadRequest", (Exception,), {})

    for name in ("telegram", "telegram.ext", "telegram.constants", "telegram.request"):
        sys.modules.setdefault(name, mod)
    sys.modules.setdefault("telegram.error", mod.error)


_ensure_telegram_mock()

from gateway.platforms.telegram import TelegramAdapter
from gateway.config import Platform, PlatformConfig
from hermes_cli import kanban_db as kb


def _make_adapter(extra=None):
    """Create a TelegramAdapter with mocked internals."""
    config = PlatformConfig(enabled=True, token="test-token", extra=extra or {})
    adapter = TelegramAdapter(config)
    adapter._bot = AsyncMock()
    adapter._app = MagicMock()
    return adapter


class _AuthRunner:
    """Minimal runner shim for callback auth tests."""

    def __init__(self, authorized: bool):
        self.authorized = authorized
        self.last_source = None

    async def _handle_message(self, event):
        return None

    def _is_user_authorized(self, source):
        self.last_source = source
        return self.authorized


class _KanbanTokenRunner(_AuthRunner):
    def __init__(self, payload):
        super().__init__(authorized=True)
        self.payload = payload

    def resolve_kanban_callback_token(self, token, *, chat_id=None, thread_id=None):
        if token != "tok" or str(chat_id or "") != str(self.payload.get("chat_id") or ""):
            return None
        if str(thread_id or "") != str(self.payload.get("thread_id") or ""):
            return None
        return dict(self.payload)


# ===========================================================================
# send_exec_approval — inline keyboard buttons
# ===========================================================================

class TestTelegramExecApproval:
    """Test the send_exec_approval method sends InlineKeyboard buttons."""

    @pytest.mark.asyncio
    async def test_sends_inline_keyboard(self):
        adapter = _make_adapter()
        mock_msg = MagicMock()
        mock_msg.message_id = 42
        adapter._bot.send_message = AsyncMock(return_value=mock_msg)

        result = await adapter.send_exec_approval(
            chat_id="12345",
            command="rm -rf /important",
            session_key="agent:main:telegram:group:12345:99",
            description="dangerous deletion",
        )

        assert result.success is True
        assert result.message_id == "42"

        adapter._bot.send_message.assert_called_once()
        kwargs = adapter._bot.send_message.call_args[1]
        assert kwargs["chat_id"] == 12345
        assert "rm -rf /important" in kwargs["text"]
        assert "dangerous deletion" in kwargs["text"]
        assert kwargs["reply_markup"] is not None  # InlineKeyboardMarkup

    @pytest.mark.asyncio
    async def test_stores_approval_state(self):
        adapter = _make_adapter()
        mock_msg = MagicMock()
        mock_msg.message_id = 42
        adapter._bot.send_message = AsyncMock(return_value=mock_msg)

        await adapter.send_exec_approval(
            chat_id="12345",
            command="echo test",
            session_key="my-session-key",
        )

        # The approval_id should map to the session_key
        assert len(adapter._approval_state) == 1
        approval_id = list(adapter._approval_state.keys())[0]
        assert adapter._approval_state[approval_id] == "my-session-key"

    @pytest.mark.asyncio
    async def test_sends_in_thread(self):
        adapter = _make_adapter()
        mock_msg = MagicMock()
        mock_msg.message_id = 42
        adapter._bot.send_message = AsyncMock(return_value=mock_msg)

        await adapter.send_exec_approval(
            chat_id="12345",
            command="ls",
            session_key="s",
            metadata={"thread_id": "999"},
        )

        kwargs = adapter._bot.send_message.call_args[1]
        assert kwargs.get("message_thread_id") == 999

    @pytest.mark.asyncio
    async def test_retries_without_thread_when_thread_not_found(self):
        adapter = _make_adapter()
        call_log = []

        class FakeBadRequest(Exception):
            pass

        async def mock_send_message(**kwargs):
            call_log.append(dict(kwargs))
            if kwargs.get("message_thread_id") is not None:
                raise FakeBadRequest("Message thread not found")
            return SimpleNamespace(message_id=42)

        adapter._bot.send_message = AsyncMock(side_effect=mock_send_message)

        result = await adapter.send_exec_approval(
            chat_id="12345",
            command="ls",
            session_key="s",
            metadata={"thread_id": "999"},
        )

        assert result.success is True
        assert len(call_log) == 2
        assert call_log[0]["message_thread_id"] == 999
        assert "message_thread_id" not in call_log[1] or call_log[1]["message_thread_id"] is None

    @pytest.mark.asyncio
    async def test_not_connected(self):
        adapter = _make_adapter()
        adapter._bot = None
        result = await adapter.send_exec_approval(
            chat_id="12345", command="ls", session_key="s"
        )
        assert result.success is False

    @pytest.mark.asyncio
    async def test_disable_link_previews_sets_preview_kwargs(self):
        adapter = _make_adapter(extra={"disable_link_previews": True})
        mock_msg = MagicMock()
        mock_msg.message_id = 42
        adapter._bot.send_message = AsyncMock(return_value=mock_msg)

        await adapter.send_exec_approval(
            chat_id="12345", command="ls", session_key="s"
        )

        kwargs = adapter._bot.send_message.call_args[1]
        assert (
            kwargs.get("disable_web_page_preview") is True
            or kwargs.get("link_preview_options") is not None
        )

    @pytest.mark.asyncio
    async def test_send_update_prompt_escapes_dynamic_prompt(self):
        adapter = _make_adapter()
        sent = {}

        async def mock_send_message(**kwargs):
            sent.update(kwargs)
            return SimpleNamespace(message_id=55)

        adapter._bot.send_message = AsyncMock(side_effect=mock_send_message)

        result = await adapter.send_update_prompt(
            chat_id="12345",
            prompt="Fix [issue]_1 and verify *markdown*",
            default="alpha_beta",
            metadata={"thread_id": "999"},
        )

        assert result.success is True
        assert "MARKDOWN_V2" in repr(sent["parse_mode"])
        assert "Fix \\[issue\\]\\_1" in sent["text"]
        assert "alpha\\_beta" in sent["text"]

    @pytest.mark.asyncio
    async def test_truncates_long_command(self):
        adapter = _make_adapter()
        mock_msg = MagicMock()
        mock_msg.message_id = 1
        adapter._bot.send_message = AsyncMock(return_value=mock_msg)

        long_cmd = "x" * 5000
        await adapter.send_exec_approval(
            chat_id="12345", command=long_cmd, session_key="s"
        )

        kwargs = adapter._bot.send_message.call_args[1]
        assert "..." in kwargs["text"]
        assert len(kwargs["text"]) < 5000


# ===========================================================================
# send() — metadata-driven inline keyboards
# ===========================================================================

@pytest.mark.asyncio
async def test_send_attaches_metadata_inline_keyboard():
    adapter = _make_adapter()

    await adapter.send(
        "12345",
        "Kanban blocked",
        metadata={
            "telegram_inline_keyboard": [[
                {"text": "Retry", "callback_data": "kb:r:default:t_12345678"},
            ]],
        },
    )

    kwargs = adapter._bot.send_message.call_args.kwargs
    assert kwargs["reply_markup"] is not None


# ===========================================================================
# _handle_callback_query — approval button clicks
# ===========================================================================

class TestTelegramApprovalCallback:
    """Test the approval callback handling in _handle_callback_query."""

    @pytest.mark.asyncio
    async def test_kanban_retry_callback_unblocks_task(self, tmp_path, monkeypatch, caplog):
        db_path = tmp_path / "kanban-callback.db"
        monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
        kb.init_db()
        conn = kb.connect()
        try:
            tid = kb.create_task(conn, title="Needs retry", assignee="worker")
            kb.claim_task(conn, tid, ttl_seconds=60, claimer="test")
            kb.block_task(conn, tid, reason="try again")
        finally:
            conn.close()

        adapter = _make_adapter()
        runner = _KanbanTokenRunner({
            "action": "r",
            "board": "default",
            "task_id": tid,
            "chat_id": "12345",
            "thread_id": "",
            "review_required": False,
        })
        adapter._message_handler = runner._handle_message
        query = AsyncMock()
        query.data = "kb:tok"
        query.message = MagicMock()
        query.message.chat_id = 12345
        query.message.chat.type = "private"
        query.message.message_thread_id = None
        query.from_user = MagicMock()
        query.from_user.id = "12345"
        query.from_user.first_name = "Norbert"
        query.answer = AsyncMock()
        update = MagicMock()
        update.callback_query = query

        caplog.set_level(logging.INFO, logger="gateway.platforms.telegram")
        with patch.dict(os.environ, {"TELEGRAM_ALLOWED_USERS": "*"}, clear=False):
            await adapter._handle_callback_query(update, MagicMock())

        conn = kb.connect()
        try:
            assert kb.get_task(conn, tid).status == "ready"
        finally:
            conn.close()
        query.answer.assert_called_once()
        adapter._bot.send_message.assert_called_once()
        sent = adapter._bot.send_message.call_args.kwargs
        assert sent["chat_id"] == 12345
        assert sent["text"].startswith("↻ Kanban retry queued: Needs retry")
        assert tid in sent["text"]
        assert "Kanban callback action=r" in caplog.text
        assert f"task={tid}" in caplog.text

    @pytest.mark.asyncio
    async def test_kanban_retry_callback_reports_already_queued_for_ready_task(self, tmp_path, monkeypatch):
        db_path = tmp_path / "kanban-retry-ready-callback.db"
        monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
        kb.init_db()
        conn = kb.connect()
        try:
            tid = kb.create_task(conn, title="Already retryable", assignee="worker")
            task = kb.get_task(conn, tid)
            assert task is not None
            assert task.status == "ready"
        finally:
            conn.close()

        adapter = _make_adapter()
        runner = _KanbanTokenRunner({
            "action": "r",
            "board": "default",
            "task_id": tid,
            "chat_id": "12345",
            "thread_id": "",
            "review_required": False,
        })
        adapter._message_handler = runner._handle_message
        query = AsyncMock()
        query.data = "kb:tok"
        query.message = MagicMock()
        query.message.chat_id = 12345
        query.message.chat.type = "private"
        query.message.message_thread_id = None
        query.from_user = MagicMock()
        query.from_user.id = "12345"
        query.from_user.first_name = "Norbert"
        query.answer = AsyncMock()
        update = MagicMock()
        update.callback_query = query

        with patch.dict(os.environ, {"TELEGRAM_ALLOWED_USERS": "*"}, clear=False):
            await adapter._handle_callback_query(update, MagicMock())

        conn = kb.connect()
        try:
            task = kb.get_task(conn, tid)
            assert task is not None
            assert task.status == "ready"
        finally:
            conn.close()
        query.answer.assert_called_once_with(text="Retry already queued.")
        adapter._bot.send_message.assert_called_once()
        sent = adapter._bot.send_message.call_args.kwargs
        assert sent["text"].startswith("↻ Kanban retry already queued: Already retryable")
        assert tid in sent["text"]

    @pytest.mark.asyncio
    async def test_kanban_archive_callback_sends_visible_confirmation(self, tmp_path, monkeypatch):
        db_path = tmp_path / "kanban-archive-callback.db"
        monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
        kb.init_db()
        conn = kb.connect()
        try:
            tid = kb.create_task(conn, title="Finished task", assignee="worker")
            kb.complete_task(conn, tid, summary="done")
        finally:
            conn.close()

        adapter = _make_adapter()
        runner = _KanbanTokenRunner({
            "action": "a",
            "board": "default",
            "task_id": tid,
            "chat_id": "12345",
            "thread_id": "999",
            "review_required": False,
        })
        adapter._message_handler = runner._handle_message
        query = AsyncMock()
        query.data = "kb:tok"
        query.message = MagicMock()
        query.message.chat_id = 12345
        query.message.chat.type = "supergroup"
        query.message.message_thread_id = 999
        query.from_user = MagicMock()
        query.from_user.id = "12345"
        query.from_user.first_name = "Norbert"
        query.answer = AsyncMock()
        update = MagicMock()
        update.callback_query = query

        with patch.dict(os.environ, {"TELEGRAM_ALLOWED_USERS": "*"}, clear=False):
            await adapter._handle_callback_query(update, MagicMock())

        conn = kb.connect()
        try:
            assert kb.get_task(conn, tid).status == "archived"
        finally:
            conn.close()
        query.answer.assert_called_once_with(text="Archived.")
        adapter._bot.send_message.assert_called_once()
        sent = adapter._bot.send_message.call_args.kwargs
        assert sent["chat_id"] == 12345
        assert sent["message_thread_id"] == 999
        assert sent["text"].startswith("🗄️ Kanban archived: Finished task")
        assert tid in sent["text"]

    @pytest.mark.asyncio
    async def test_kanban_handle_automatically_callback_creates_review_task(self, tmp_path, monkeypatch):
        db_path = tmp_path / "kanban-auto-review.db"
        monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
        kb.init_db()
        conn = kb.connect()
        try:
            tid = kb.create_task(
                conn,
                title="Needs review",
                assignee="worker",
                workspace_kind="dir",
                workspace_path=str(tmp_path),
            )
            kb.claim_task(conn, tid, ttl_seconds=60, claimer="test")
            kb.block_task(conn, tid, reason="review-required: inspect")
        finally:
            conn.close()

        adapter = _make_adapter()
        runner = _KanbanTokenRunner({
            "action": "h",
            "board": "default",
            "task_id": tid,
            "chat_id": "12345",
            "thread_id": "",
            "review_required": True,
        })
        adapter._message_handler = runner._handle_message
        query = AsyncMock()
        query.data = "kb:tok"
        query.message = MagicMock()
        query.message.chat_id = 12345
        query.message.chat.type = "private"
        query.message.message_thread_id = None
        query.from_user = MagicMock()
        query.from_user.id = "12345"
        query.from_user.first_name = "Norbert"
        query.answer = AsyncMock()
        update = MagicMock()
        update.callback_query = query

        with patch.dict(os.environ, {"TELEGRAM_ALLOWED_USERS": "*"}, clear=False):
            await adapter._handle_callback_query(update, MagicMock())

        conn = kb.connect()
        try:
            task = kb.get_task(conn, tid)
            assert task is not None
            assert task.status == "blocked"
            comments = kb.list_comments(conn, tid)
            review_comment = next(c.body for c in comments if "background review task created:" in c.body)
            review_id = review_comment.rsplit(":", 1)[1].strip()
            review_task = kb.get_task(conn, review_id)
            assert review_task is not None
            assert review_task.title.startswith(f"Review {tid}:")
            assert review_task.assignee == "reviewer"
            assert review_task.workspace_kind == "dir"
            assert review_task.workspace_path == str(tmp_path)
            subs = kb.list_notify_subs(conn, review_id)
            assert len(subs) == 1
            assert subs[0]["platform"] == "telegram"
            assert subs[0]["chat_id"] == "12345"
        finally:
            conn.close()
        query.answer.assert_called_once_with(text="Review & fix queued.")
        adapter._bot.send_message.assert_called_once()
        sent = adapter._bot.send_message.call_args.kwargs
        assert sent["chat_id"] == 12345
        assert sent["text"].startswith("🤖 Kanban review queued:")
        assert tid in sent["text"]

    @pytest.mark.asyncio
    async def test_kanban_handle_automatically_requires_review_required_token(self, tmp_path, monkeypatch):
        db_path = tmp_path / "kanban-auto-review-scope.db"
        monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
        kb.init_db()
        conn = kb.connect()
        try:
            tid = kb.create_task(conn, title="Needs input", assignee="worker")
            kb.claim_task(conn, tid, ttl_seconds=60, claimer="test")
            kb.block_task(conn, tid, reason="needs API key")
        finally:
            conn.close()

        adapter = _make_adapter()
        runner = _KanbanTokenRunner({
            "action": "h",
            "board": "default",
            "task_id": tid,
            "chat_id": "12345",
            "thread_id": "",
            "review_required": False,
        })
        adapter._message_handler = runner._handle_message
        query = AsyncMock()
        query.data = "kb:tok"
        query.message = MagicMock()
        query.message.chat_id = 12345
        query.message.chat.type = "private"
        query.message.message_thread_id = None
        query.from_user = MagicMock()
        query.from_user.id = "12345"
        query.from_user.first_name = "Norbert"
        query.answer = AsyncMock()
        update = MagicMock()
        update.callback_query = query

        with patch.dict(os.environ, {"TELEGRAM_ALLOWED_USERS": "*"}, clear=False):
            await adapter._handle_callback_query(update, MagicMock())

        conn = kb.connect()
        try:
            comments = kb.list_comments(conn, tid)
            assert not any("background review task created:" in c.body for c in comments)
        finally:
            conn.close()
        query.answer.assert_called_once_with(text="Review & fix only applies to review-required tasks.")

    @pytest.mark.asyncio
    async def test_kanban_approve_done_callback_sends_visible_confirmation(self, tmp_path, monkeypatch):
        db_path = tmp_path / "kanban-approve-visible.db"
        monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
        kb.init_db()
        conn = kb.connect()
        try:
            tid = kb.create_task(conn, title="Needs review", assignee="worker")
            kb.claim_task(conn, tid, ttl_seconds=60, claimer="test")
            kb.block_task(conn, tid, reason="review-required: inspect")
        finally:
            conn.close()

        adapter = _make_adapter()
        runner = _KanbanTokenRunner({
            "action": "d",
            "board": "default",
            "task_id": tid,
            "chat_id": "12345",
            "thread_id": "",
            "review_required": True,
        })
        adapter._message_handler = runner._handle_message
        query = AsyncMock()
        query.data = "kb:tok"
        query.message = MagicMock()
        query.message.chat_id = 12345
        query.message.chat.type = "private"
        query.message.message_thread_id = None
        query.from_user = MagicMock()
        query.from_user.id = "12345"
        query.from_user.first_name = "Norbert"
        query.answer = AsyncMock()
        update = MagicMock()
        update.callback_query = query

        with patch.dict(os.environ, {"TELEGRAM_ALLOWED_USERS": "*"}, clear=False):
            await adapter._handle_callback_query(update, MagicMock())

        conn = kb.connect()
        try:
            assert kb.get_task(conn, tid).status == "done"
        finally:
            conn.close()
        query.answer.assert_called_once_with(text="Approved done.")
        adapter._bot.send_message.assert_called_once()
        sent = adapter._bot.send_message.call_args.kwargs
        assert sent["chat_id"] == 12345
        assert sent["text"].startswith("✅ Kanban approved done: Needs review")
        assert tid in sent["text"]

    @pytest.mark.asyncio
    async def test_kanban_summary_callback_sends_cockpit_card_with_worker_report(self, tmp_path, monkeypatch):
        db_path = tmp_path / "kanban-summary-callback.db"
        monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
        kb.init_db()
        conn = kb.connect()
        try:
            parent_id = kb.create_task(conn, title="Original request", assignee="planner")
            kb.complete_task(conn, parent_id, summary="planner handoff ready")
            tid = kb.create_task(conn, title="Improve Telegram summary", assignee="builder", parents=[parent_id])
            kb.claim_task(conn, tid, ttl_seconds=60, claimer="test")
            kb.add_comment(
                conn,
                tid,
                "builder",
                "review-required handoff:\n"
                "## Result\nBuilt compact Telegram cockpit card.\n"
                "## Files changed\n- gateway/platforms/telegram.py\n"
                "## Verification\npytest tests/gateway/test_telegram_approval_buttons.py -q\n"
                "## Caveats\nNeeds human review before merge.",
            )
            kb.block_task(conn, tid, reason="review-required: inspect richer summary UX")
            child_id = kb.create_task(conn, title="Review summary UX", assignee="reviewer", parents=[tid])
        finally:
            conn.close()

        adapter = _make_adapter()
        runner = _KanbanTokenRunner({
            "action": "s",
            "board": "default",
            "task_id": tid,
            "chat_id": "12345",
            "thread_id": "",
            "review_required": True,
        })
        adapter._message_handler = runner._handle_message
        query = AsyncMock()
        query.data = "kb:tok"
        query.message = MagicMock()
        query.message.chat_id = 12345
        query.message.chat.type = "private"
        query.message.message_thread_id = None
        query.from_user = MagicMock()
        query.from_user.id = "12345"
        query.from_user.first_name = "Norbert"
        query.answer = AsyncMock()
        update = MagicMock()
        update.callback_query = query

        with patch.dict(os.environ, {"TELEGRAM_ALLOWED_USERS": "*"}, clear=False):
            await adapter._handle_callback_query(update, MagicMock())

        adapter._bot.send_message.assert_called_once()
        sent = adapter._bot.send_message.call_args.kwargs
        text = sent["text"]
        assert text.startswith("📋 Kanban cockpit")
        assert f"Improve Telegram summary ({tid})" in text
        assert "Status: blocked" in text
        assert "Assignee: builder" in text
        assert "Result: Built compact Telegram cockpit card." in text
        assert "Files changed:" in text
        assert "gateway/platforms/telegram.py" in text
        assert "Verification: pytest tests/gateway/test_telegram_approval_buttons.py -q" in text
        assert "Caveats: Needs human review before merge." in text
        assert f"Parents: Original request ({parent_id}, done)" in text
        assert f"Children: Review summary UX ({child_id}, todo)" in text
        assert "Next: Hermes can handle this: tap Review & fix to queue an independent verifier/fix loop, or Approve only if you accept it as final." in text
        assert len(text) <= 3500
        query.answer.assert_called_once_with(text="Summary sent.")

    @pytest.mark.asyncio
    async def test_kanban_summary_callback_formats_fenced_json_review_handoff(self, tmp_path, monkeypatch):
        db_path = tmp_path / "kanban-summary-fenced-json.db"
        monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
        kb.init_db()
        conn = kb.connect()
        try:
            tid = kb.create_task(conn, title="Fix Telegram details", assignee="builder")
            kb.claim_task(conn, tid, ttl_seconds=60, claimer="test")
            long_tests_run = [
                (
                    "python -m pytest tests/gateway/test_telegram_approval_buttons.py::"
                    f"TestTelegramApprovalCallback::test_real_long_handoff_case_{idx} -q -o addopts="
                )
                for idx in range(16)
            ]
            long_tests_run.append(
                "smoke kb:s callback against t_110c8f49 -> returned Summary sent and captured Telegram text"
            )
            handoff = {
                "changed_files": [
                    "gateway/platforms/telegram.py",
                    "tests/gateway/test_telegram_approval_buttons.py",
                ],
                "tests_run": long_tests_run,
                "result": (
                    "Formatted fenced JSON review handoff comments into a cockpit mini-report. "
                    "Previous smoke still exposed embedded ```json fences from JSON string values."
                ),
                "caveats": [
                    "Needs human review before merge.",
                    "Real t_110c8f49 handoff had long tests_run entries before caveats.",
                ],
                "suggested_next_action": "Restart the Telegram gateway after approval.",
            }
            kb.add_comment(
                conn,
                tid,
                "builder",
                "review-required handoff:\n```json\n" + json.dumps(handoff, indent=2) + "\n```",
            )
            kb.block_task(conn, tid, reason="review-required: fenced JSON handoff formatting")
        finally:
            conn.close()

        adapter = _make_adapter()
        runner = _KanbanTokenRunner({
            "action": "s",
            "board": "default",
            "task_id": tid,
            "chat_id": "12345",
            "thread_id": "",
            "review_required": True,
        })
        adapter._message_handler = runner._handle_message
        query = AsyncMock()
        query.data = "kb:tok"
        query.message = MagicMock()
        query.message.chat_id = 12345
        query.message.chat.type = "private"
        query.message.message_thread_id = None
        query.from_user = MagicMock()
        query.from_user.id = "12345"
        query.answer = AsyncMock()
        update = MagicMock()
        update.callback_query = query

        with patch.dict(os.environ, {"TELEGRAM_ALLOWED_USERS": "*"}, clear=False):
            await adapter._handle_callback_query(update, MagicMock())

        assert adapter._bot is not None
        adapter._bot.send_message.assert_called_once()
        text = adapter._bot.send_message.call_args.kwargs["text"]
        assert "```" not in text
        assert "review-required handoff" not in text
        assert "Result: Formatted fenced JSON review handoff comments into a cockpit mini-report." in text
        assert "Files changed:" in text
        assert "gateway/platforms/telegram.py" in text
        assert "tests/gateway/test_telegram_approval_buttons.py" in text
        assert "Verification: python -m pytest tests/gateway/test_telegram_approval_buttons.py::" in text
        assert "Caveats: Needs human review before merge." in text
        assert "Suggested next action: Restart the Telegram gateway after approval." in text
        assert "Next: Hermes can handle this: tap Review & fix to queue an independent verifier/fix loop, or Approve only if you accept it as final." in text
        query.answer.assert_called_once_with(text="Summary sent.")

    @pytest.mark.asyncio
    async def test_kanban_summary_callback_surfaces_metadata_evidence(self, tmp_path, monkeypatch):
        db_path = tmp_path / "kanban-summary-metadata.db"
        monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
        kb.init_db()
        conn = kb.connect()
        try:
            tid = kb.create_task(conn, title="Ship tested change", assignee="builder")
            kb.claim_task(conn, tid, ttl_seconds=60, claimer="test")
            kb.complete_task(
                conn,
                tid,
                summary="## Result\nFeature shipped.\n\n## Caveats\nNo known caveats.",
                metadata={
                    "changed_files": ["gateway/platforms/telegram.py", "tests/gateway/test_telegram_approval_buttons.py"],
                    "tests_run": 2,
                    "tests_passed": 2,
                    "verification": ["pytest tests/gateway/test_telegram_approval_buttons.py -q"],
                },
            )
        finally:
            conn.close()

        adapter = _make_adapter()
        runner = _KanbanTokenRunner({
            "action": "v",
            "board": "default",
            "task_id": tid,
            "chat_id": "12345",
            "thread_id": "",
            "review_required": False,
        })
        adapter._message_handler = runner._handle_message
        query = AsyncMock()
        query.data = "kb:tok"
        query.message = MagicMock()
        query.message.chat_id = 12345
        query.message.chat.type = "private"
        query.message.message_thread_id = None
        query.from_user = MagicMock()
        query.from_user.id = "12345"
        query.answer = AsyncMock()
        update = MagicMock()
        update.callback_query = query

        with patch.dict(os.environ, {"TELEGRAM_ALLOWED_USERS": "*"}, clear=False):
            await adapter._handle_callback_query(update, MagicMock())

        text = adapter._bot.send_message.call_args.kwargs["text"]
        assert "Changed files:" in text
        assert "gateway/platforms/telegram.py" in text
        assert "tests/gateway/test_telegram_approval_buttons.py" in text
        assert "Verification:" in text
        assert "2/2 tests passed" in text
        assert "pytest tests/gateway/test_telegram_approval_buttons.py -q" in text
        assert "Next: archive if this card is no longer relevant to the active board." in text

    @pytest.mark.asyncio
    async def test_kanban_summary_callback_skips_heading_only_run_summary_for_task_result(self, tmp_path, monkeypatch):
        db_path = tmp_path / "kanban-heading-only-summary.db"
        monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
        kb.init_db()
        conn = kb.connect()
        try:
            tid = kb.create_task(conn, title="Review useful summary UX", assignee="reviewer")
            kb.claim_task(conn, tid, ttl_seconds=60, claimer="test")
            kb.complete_task(
                conn,
                tid,
                summary="## Result",
                result=(
                    "## Result\n"
                    "Fixed the Show summary callback fallback.\n\n"
                    "## Files changed\n"
                    "- gateway/platforms/telegram.py\n\n"
                    "## Verification\n"
                    "pytest tests/gateway/test_telegram_approval_buttons.py -q\n\n"
                    "## Problems\n"
                    "None.\n\n"
                    "## Suggested next task\n"
                    "Restart the Telegram gateway."
                ),
            )
        finally:
            conn.close()

        adapter = _make_adapter()
        runner = _KanbanTokenRunner({
            "action": "v",
            "board": "default",
            "task_id": tid,
            "chat_id": "12345",
            "thread_id": "",
            "review_required": False,
        })
        adapter._message_handler = runner._handle_message
        query = AsyncMock()
        query.data = "kb:tok"
        query.message = MagicMock()
        query.message.chat_id = 12345
        query.message.chat.type = "private"
        query.message.message_thread_id = None
        query.from_user = MagicMock()
        query.from_user.id = "12345"
        query.answer = AsyncMock()
        update = MagicMock()
        update.callback_query = query

        with patch.dict(os.environ, {"TELEGRAM_ALLOWED_USERS": "*"}, clear=False):
            await adapter._handle_callback_query(update, MagicMock())

        text = adapter._bot.send_message.call_args.kwargs["text"]
        assert "Summary: ## Result" not in text
        assert "Fixed the Show summary callback fallback." in text
        assert "Files changed:" in text
        assert "gateway/platforms/telegram.py" in text
        assert "Verification:" in text
        assert "pytest tests/gateway/test_telegram_approval_buttons.py -q" in text
        assert "Suggested next task:" in text
        assert "Restart the Telegram gateway." in text
        query.answer.assert_called_once_with(text="Summary sent.")

    @pytest.mark.asyncio
    async def test_kanban_approve_done_requires_review_required_token(self, tmp_path, monkeypatch):
        db_path = tmp_path / "kanban-approve-scope.db"
        monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
        kb.init_db()
        conn = kb.connect()
        try:
            tid = kb.create_task(conn, title="Needs input", assignee="worker")
            kb.claim_task(conn, tid, ttl_seconds=60, claimer="test")
            kb.block_task(conn, tid, reason="needs a decision")
        finally:
            conn.close()

        adapter = _make_adapter()
        runner = _KanbanTokenRunner({
            "action": "d",
            "board": "default",
            "task_id": tid,
            "chat_id": "12345",
            "thread_id": "",
            "review_required": False,
        })
        adapter._message_handler = runner._handle_message
        query = AsyncMock()
        query.data = "kb:tok"
        query.message = MagicMock()
        query.message.chat_id = 12345
        query.message.chat.type = "private"
        query.message.message_thread_id = None
        query.from_user = MagicMock()
        query.from_user.id = "12345"
        query.from_user.first_name = "Norbert"
        query.answer = AsyncMock()
        update = MagicMock()
        update.callback_query = query

        with patch.dict(os.environ, {"TELEGRAM_ALLOWED_USERS": "*"}, clear=False):
            await adapter._handle_callback_query(update, MagicMock())

        conn = kb.connect()
        try:
            task = kb.get_task(conn, tid)
            assert task is not None
            assert task.status == "blocked"
        finally:
            conn.close()
        query.answer.assert_called_once_with(text="Approve done only applies to review-required tasks.")

    @pytest.mark.asyncio
    async def test_kanban_approve_done_rejects_stale_review_token_after_reblock(self, tmp_path, monkeypatch):
        db_path = tmp_path / "kanban-approve-stale-state.db"
        monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
        kb.init_db()
        conn = kb.connect()
        try:
            tid = kb.create_task(conn, title="Needs review then input", assignee="worker")
            kb.claim_task(conn, tid, ttl_seconds=60, claimer="test")
            kb.block_task(conn, tid, reason="review-required: inspect")
            old_block = [ev for ev in kb.list_events(conn, tid) if ev.kind == "blocked"][-1]
            assert old_block.payload["reason"] == "review-required: inspect"
            kb.unblock_task(conn, tid)
            kb.claim_task(conn, tid, ttl_seconds=60, claimer="test-2")
            kb.block_task(conn, tid, reason="need API key")
        finally:
            conn.close()

        adapter = _make_adapter()
        runner = _KanbanTokenRunner({
            "action": "d",
            "board": "default",
            "task_id": tid,
            "chat_id": "12345",
            "thread_id": "",
            "review_required": True,
            "blocked_event_id": old_block.id,
            "blocked_run_id": old_block.run_id,
            "blocked_reason": "review-required: inspect",
        })
        adapter._message_handler = runner._handle_message
        query = AsyncMock()
        query.data = "kb:tok"
        query.message = MagicMock()
        query.message.chat_id = 12345
        query.message.chat.type = "private"
        query.message.message_thread_id = None
        query.from_user = MagicMock()
        query.from_user.id = "12345"
        query.from_user.first_name = "Norbert"
        query.answer = AsyncMock()
        update = MagicMock()
        update.callback_query = query

        with patch.dict(os.environ, {"TELEGRAM_ALLOWED_USERS": "*"}, clear=False):
            await adapter._handle_callback_query(update, MagicMock())

        conn = kb.connect()
        try:
            task = kb.get_task(conn, tid)
            assert task is not None
            assert task.status == "blocked"
            latest_block = [ev for ev in kb.list_events(conn, tid) if ev.kind == "blocked"][-1]
            assert latest_block.payload["reason"] == "need API key"
        finally:
            conn.close()
        query.answer.assert_called_once_with(text="Kanban action is stale; request a fresh notification.")
        adapter._bot.send_message.assert_not_called()

    @pytest.mark.asyncio
    async def test_resolves_approval_on_click(self):
        adapter = _make_adapter()
        # Set up approval state
        adapter._approval_state[1] = "agent:main:telegram:group:12345:99"

        # Mock callback query
        query = AsyncMock()
        query.data = "ea:once:1"
        query.message = MagicMock()
        query.message.chat_id = 12345
        query.from_user = MagicMock()
        query.from_user.first_name = "Norbert"
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()

        update = MagicMock()
        update.callback_query = query
        context = MagicMock()
        query.from_user.id = "12345"

        with patch.dict(os.environ, {"TELEGRAM_ALLOWED_USERS": "*"}, clear=False):
            with patch("tools.approval.resolve_gateway_approval", return_value=1) as mock_resolve:
                await adapter._handle_callback_query(update, context)

        mock_resolve.assert_called_once_with("agent:main:telegram:group:12345:99", "once")
        query.answer.assert_called_once()
        query.edit_message_text.assert_called_once()

        # State should be cleaned up
        assert 1 not in adapter._approval_state

    @pytest.mark.asyncio
    async def test_resume_typing_after_inline_approval(self):
        """Clicking an inline approval button must un-pause the chat's typing.

        Regression for #27853: the text /approve path resumed typing, but the
        ea: callback path did not, so the typing indicator stayed gone for the
        rest of a long-running turn after a button click.
        """
        adapter = _make_adapter()
        adapter._approval_state[5] = "agent:main:telegram:group:12345:99"
        adapter.pause_typing_for_chat("12345")
        assert "12345" in adapter._typing_paused

        query = AsyncMock()
        query.data = "ea:once:5"
        query.message = MagicMock()
        query.message.chat_id = 12345
        query.from_user = MagicMock()
        query.from_user.first_name = "Norbert"
        query.from_user.id = "12345"
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()

        update = MagicMock()
        update.callback_query = query
        context = MagicMock()

        with patch.dict(os.environ, {"TELEGRAM_ALLOWED_USERS": "*"}, clear=False):
            with patch("tools.approval.resolve_gateway_approval", return_value=1):
                await adapter._handle_callback_query(update, context)

        assert "12345" not in adapter._typing_paused

    @pytest.mark.asyncio
    async def test_typing_stays_paused_when_resolve_returns_zero(self):
        """If resolve_gateway_approval reports 0 resolves, the agent thread
        was never unblocked, so typing should NOT be force-resumed."""
        adapter = _make_adapter()
        adapter._approval_state[6] = "agent:main:telegram:group:12345:99"
        adapter.pause_typing_for_chat("12345")

        query = AsyncMock()
        query.data = "ea:once:6"
        query.message = MagicMock()
        query.message.chat_id = 12345
        query.from_user = MagicMock()
        query.from_user.first_name = "Norbert"
        query.from_user.id = "12345"
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()

        update = MagicMock()
        update.callback_query = query
        context = MagicMock()

        with patch.dict(os.environ, {"TELEGRAM_ALLOWED_USERS": "*"}, clear=False):
            with patch("tools.approval.resolve_gateway_approval", return_value=0):
                await adapter._handle_callback_query(update, context)

        assert "12345" in adapter._typing_paused

    @pytest.mark.asyncio
    async def test_approval_callback_escapes_dynamic_user_name(self):
        adapter = _make_adapter()
        adapter._approval_state[3] = "agent:main:telegram:group:12345:99"

        query = AsyncMock()
        query.data = "ea:once:3"
        query.message = MagicMock()
        query.message.chat_id = 12345
        query.from_user = MagicMock()
        query.from_user.first_name = "Alice_Bob"
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()

        update = MagicMock()
        update.callback_query = query
        context = MagicMock()
        query.from_user.id = "12345"

        with patch.dict(os.environ, {"TELEGRAM_ALLOWED_USERS": "*"}, clear=False):
            with patch("tools.approval.resolve_gateway_approval", return_value=1):
                await adapter._handle_callback_query(update, context)

        edit_kwargs = query.edit_message_text.call_args[1]
        assert "MARKDOWN_V2" in repr(edit_kwargs["parse_mode"])
        assert "Alice\\_Bob" in edit_kwargs["text"]
        assert "Approved once" in edit_kwargs["text"]

    @pytest.mark.asyncio
    async def test_deny_button(self):
        adapter = _make_adapter()
        adapter._approval_state[2] = "some-session"

        query = AsyncMock()
        query.data = "ea:deny:2"
        query.message = MagicMock()
        query.message.chat_id = 12345
        query.from_user = MagicMock()
        query.from_user.first_name = "Alice"
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()

        update = MagicMock()
        update.callback_query = query
        context = MagicMock()
        query.from_user.id = "12345"

        with patch.dict(os.environ, {"TELEGRAM_ALLOWED_USERS": "*"}, clear=False):
            with patch("tools.approval.resolve_gateway_approval", return_value=1) as mock_resolve:
                await adapter._handle_callback_query(update, context)

        mock_resolve.assert_called_once_with("some-session", "deny")
        edit_kwargs = query.edit_message_text.call_args[1]
        assert "Denied" in edit_kwargs["text"]

    @pytest.mark.asyncio
    async def test_approval_callback_rejects_user_blocked_by_global_allowlist(self):
        adapter = _make_adapter()
        adapter._approval_state[7] = "agent:main:telegram:group:12345:99"
        runner = _AuthRunner(authorized=False)
        adapter._message_handler = runner._handle_message

        query = AsyncMock()
        query.data = "ea:once:7"
        query.message = MagicMock()
        query.message.chat_id = 12345
        query.message.chat.type = "private"
        query.from_user = MagicMock()
        query.from_user.id = 222
        query.from_user.first_name = "Mallory"
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()

        update = MagicMock()
        update.callback_query = query
        context = MagicMock()

        with patch("tools.approval.resolve_gateway_approval") as mock_resolve:
            await adapter._handle_callback_query(update, context)

        mock_resolve.assert_not_called()
        query.answer.assert_called_once()
        assert "not authorized" in query.answer.call_args[1]["text"].lower()
        query.edit_message_text.assert_not_called()
        assert adapter._approval_state[7] == "agent:main:telegram:group:12345:99"
        assert runner.last_source is not None
        assert runner.last_source.platform == Platform.TELEGRAM
        assert runner.last_source.user_id == "222"
        assert runner.last_source.chat_id == "12345"

    @pytest.mark.asyncio
    async def test_already_resolved(self):
        adapter = _make_adapter()
        # No state for approval_id 99 — already resolved

        query = AsyncMock()
        query.data = "ea:once:99"
        query.message = MagicMock()
        query.message.chat_id = 12345
        query.from_user = MagicMock()
        query.from_user.first_name = "Bob"
        query.answer = AsyncMock()

        update = MagicMock()
        update.callback_query = query
        context = MagicMock()
        query.from_user.id = "12345"

        with patch.dict(os.environ, {"TELEGRAM_ALLOWED_USERS": "*"}, clear=False):
            with patch("tools.approval.resolve_gateway_approval") as mock_resolve:
                await adapter._handle_callback_query(update, context)

        # Should NOT resolve — already handled
        mock_resolve.assert_not_called()
        # Should still ack with "already resolved" message
        query.answer.assert_called_once()
        assert "already been resolved" in query.answer.call_args[1]["text"]

    @pytest.mark.asyncio
    async def test_model_picker_callback_not_affected(self):
        """Ensure model picker callbacks still route correctly."""
        adapter = _make_adapter()

        query = AsyncMock()
        query.data = "mp:some_provider"
        query.message = MagicMock()
        query.message.chat_id = 12345
        query.from_user = MagicMock()

        update = MagicMock()
        update.callback_query = query
        context = MagicMock()

        # Model picker callback should be handled (not crash)
        # We just verify it doesn't try to resolve an approval
        with patch("tools.approval.resolve_gateway_approval") as mock_resolve:
            with patch.object(adapter, "_handle_model_picker_callback", new_callable=AsyncMock):
                await adapter._handle_callback_query(update, context)

        mock_resolve.assert_not_called()

    @pytest.mark.asyncio
    async def test_update_prompt_callback_not_affected(self, tmp_path):
        """Ensure update prompt callbacks still work."""
        adapter = _make_adapter()

        query = AsyncMock()
        query.data = "update_prompt:y"
        query.message = MagicMock()
        query.message.chat_id = 12345
        query.from_user = MagicMock()
        query.from_user.id = 123
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()

        update = MagicMock()
        update.callback_query = query
        context = MagicMock()

        with patch("tools.approval.resolve_gateway_approval") as mock_resolve:
            with patch("hermes_constants.get_hermes_home", return_value=tmp_path):
                # Allow the caller — the new fail-closed allowlist gate
                # (#24457) rejects empty TELEGRAM_ALLOWED_USERS, but this
                # test isn't exercising that gate; it's verifying the
                # update_prompt callback still writes the response.
                with patch.dict(os.environ, {"TELEGRAM_ALLOWED_USERS": "*"}):
                    await adapter._handle_callback_query(update, context)

        # Should NOT have triggered approval resolution
        mock_resolve.assert_not_called()
        assert (tmp_path / ".update_response").read_text() == "y"

    @pytest.mark.asyncio
    async def test_update_prompt_callback_rejects_unauthorized_user(self, tmp_path):
        """Update prompt buttons should honor TELEGRAM_ALLOWED_USERS."""
        adapter = _make_adapter()

        query = AsyncMock()
        query.data = "update_prompt:y"
        query.message = MagicMock()
        query.message.chat_id = 12345
        query.from_user = MagicMock()
        query.from_user.id = 222
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()

        update = MagicMock()
        update.callback_query = query
        context = MagicMock()

        with patch("hermes_constants.get_hermes_home", return_value=tmp_path):
            with patch.dict(os.environ, {"TELEGRAM_ALLOWED_USERS": "111"}):
                await adapter._handle_callback_query(update, context)

        query.answer.assert_called_once()
        assert "not authorized" in query.answer.call_args[1]["text"].lower()
        query.edit_message_text.assert_not_called()
        assert not (tmp_path / ".update_response").exists()

    @pytest.mark.asyncio
    async def test_update_prompt_callback_rejects_user_blocked_by_global_allowlist(self, tmp_path):
        adapter = _make_adapter()
        runner = _AuthRunner(authorized=False)
        adapter._message_handler = runner._handle_message

        query = AsyncMock()
        query.data = "update_prompt:y"
        query.message = MagicMock()
        query.message.chat_id = 12345
        query.message.chat.type = "private"
        query.from_user = MagicMock()
        query.from_user.id = 222
        query.from_user.first_name = "Mallory"
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()

        update = MagicMock()
        update.callback_query = query
        context = MagicMock()

        with patch("hermes_constants.get_hermes_home", return_value=tmp_path):
            with patch.dict(os.environ, {"TELEGRAM_ALLOWED_USERS": ""}):
                await adapter._handle_callback_query(update, context)

        query.answer.assert_called_once()
        assert "not authorized" in query.answer.call_args[1]["text"].lower()
        query.edit_message_text.assert_not_called()
        assert not (tmp_path / ".update_response").exists()
        assert runner.last_source is not None
        assert runner.last_source.platform == Platform.TELEGRAM
        assert runner.last_source.user_id == "222"

    @pytest.mark.asyncio
    async def test_update_prompt_callback_allows_authorized_user(self, tmp_path):
        """Allowed Telegram users can still answer update prompt buttons."""
        adapter = _make_adapter()

        query = AsyncMock()
        query.data = "update_prompt:n"
        query.message = MagicMock()
        query.message.chat_id = 12345
        query.from_user = MagicMock()
        query.from_user.id = 111
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()

        update = MagicMock()
        update.callback_query = query
        context = MagicMock()

        with patch("hermes_constants.get_hermes_home", return_value=tmp_path):
            with patch.dict(os.environ, {"TELEGRAM_ALLOWED_USERS": "111"}):
                await adapter._handle_callback_query(update, context)

        query.answer.assert_called_once()
        query.edit_message_text.assert_called_once()
        assert (tmp_path / ".update_response").read_text() == "n"
