"""Dispatch state transitions and journal persistence without network."""

import asyncio
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

from omnigent_ctl.dispatch import DispatchError, Engine, Target
from omnigent_ctl.journal import Journal, backup, open_journal, restore

SERVER = "https://example.invalid"
HOST, AGENT, SID, ITEM = "host_fixture", "ag_fixture", "conv_fixture", "item_fixture"
TARGET = Target("op_first", HOST, AGENT, "/workspace/fixture")
RESUME = Target("op_second", HOST, AGENT)


class EngineTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        db = self.enterContext(closing(sqlite3.connect(":memory:")))
        self.journal = Journal(db, SERVER)
        self.transport = Mock()
        self.host = {"host_id": HOST, "status": "online", "configured_harnesses": {"codex": True}}
        self.transport.client.list_hosts = AsyncMock(return_value=[self.host])
        self.transport.client.sessions.list_registered_agents = AsyncMock(return_value=[
            SimpleNamespace(id=AGENT, harness="codex"),
        ])
        self.state = {"session_id": SID, "host_id": HOST, "agent_id": AGENT, "harness": "codex",
                      "archived": False, "host_online": True, "runner_ready": True, "status": "idle"}
        self.transport.snapshot = AsyncMock(return_value=self.state)
        self.transport.create = AsyncMock(return_value=SID)
        self.transport.send = AsyncMock(return_value={"queued": True, "item_id": ITEM})
        self.engine = Engine(self.transport, self.journal, 0.03)

    async def task(self, target=TARGET, **kwargs):
        return await self.engine.dispatch(target, "synthetic prompt", execute=True, **kwargs)

    async def test_create_and_send_once_on_registered_managed_host(self):
        self.host["sandbox_provider"] = "fixture"
        result = await self.task()
        self.assertEqual((result.session_id, result.item_id, result.stage), (SID, ITEM, "accepted"))
        self.transport.create.assert_awaited_once_with(TARGET)
        self.transport.send.assert_awaited_once()
        with self.assertRaisesRegex(DispatchError, "already recorded"):
            await self.task()
        self.transport.create.assert_awaited_once()
        self.transport.send.assert_awaited_once()

    async def test_resume_uses_new_operation_and_never_creates(self):
        self.transport.client.sessions.list_registered_agents.return_value = []
        result = await self.task(RESUME, session_id=SID)
        self.assertEqual(result.stage, "accepted")
        self.transport.create.assert_not_awaited()
        self.transport.send.assert_awaited_once()

    async def test_explicit_intent_precedes_preflight(self):
        with self.assertRaisesRegex(DispatchError, "execution intent"):
            await self.engine.dispatch(TARGET, "fixture", execute=False)
        self.transport.client.list_hosts.assert_not_awaited()

    async def test_offline_or_wrong_host_does_not_create(self):
        self.host["status"] = "offline"
        with self.assertRaisesRegex(DispatchError, "Host is unavailable"):
            await self.task()
        self.transport.create.assert_not_awaited()

    async def test_wrong_binding_or_archived_does_not_send(self):
        for fields in (
            {"host_id": "host_other"}, {"agent_id": "ag_other"},
            {"harness": "other"}, {"archived": True},
        ):
            with self.subTest(fields=fields):
                self.transport.snapshot.return_value = {**self.state, **fields}
                with self.assertRaises(DispatchError):
                    await self.task(RESUME, session_id=SID)
        self.transport.send.assert_not_awaited()

    async def test_runner_readiness_timeout_does_not_send(self):
        self.state["runner_ready"] = False
        self.assertEqual((await self.task()).stage, "blocked")
        self.transport.send.assert_not_awaited()

    async def test_unknown_create_journals_before_post_and_never_replays(self):
        async def failure(_target):
            self.assertEqual(self.journal.get(TARGET.operation_id).stage, "creating")
            raise TimeoutError("synthetic")
        self.transport.create.side_effect = failure
        self.assertEqual((await self.task()).stage, "unknown_create")
        with self.assertRaises(DispatchError):
            await self.task()
        self.transport.create.assert_awaited_once()
        self.transport.send.assert_not_awaited()

    async def test_unknown_send_retains_lock_and_never_replays(self):
        async def failure(_sid, _prompt):
            self.assertEqual(self.journal.get(TARGET.operation_id).stage, "sending")
            raise TimeoutError("synthetic")
        self.transport.send.side_effect = failure
        self.assertEqual((await self.task()).stage, "unknown_send")
        self.assertEqual((await self.task(RESUME, session_id=SID)).stage, "blocked")
        self.transport.send.assert_awaited_once()

    async def test_exact_result_releases_matching_session(self):
        receipt = await self.task()
        payload = {"session_id": SID, "item_id": ITEM, "response_id": "resp_fixture",
                   "status": "completed", "completion_verified": True}
        self.journal.finish(receipt, {**payload, "item_id": "item_other"})
        self.assertEqual(self.journal.get(receipt.operation_id).stage, "accepted")
        self.journal.finish(receipt, {**payload, "completion_verified": False})
        self.assertEqual(self.journal.get(receipt.operation_id).stage, "accepted")
        self.journal.finish(receipt, payload)
        self.assertEqual(self.journal.get(receipt.operation_id).stage, "completed")
        self.assertEqual((await self.task(RESUME, session_id=SID)).stage, "accepted")

    async def test_native_pending_ack_is_unverified_and_retains_lock(self):
        self.transport.send.return_value = {"queued": True, "pending_id": "pending_" + "0" * 32}
        receipt = await self.task()
        self.assertEqual(receipt.stage, "unverified")
        self.assertIsNone(receipt.item_id)
        self.assertEqual((await self.task(RESUME, session_id=SID)).stage, "blocked")

    async def test_crash_in_flight_is_unknown_on_status(self):
        self.journal.claim(TARGET, "codex", None)
        record = self.journal.advance(TARGET.operation_id, "claimed", "creating")
        self.assertEqual(record.public(recovery=True)["stage"], "unknown_create")


class PersistentJournalTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.root = directory / "state"

    def test_wal_private_permissions_and_backup_restores_reservation(self):
        with open_journal(self.root, SERVER) as journal:
            self.assertEqual(journal.db.execute("PRAGMA journal_mode").fetchone(), ("wal",))
            journal.claim(RESUME, "codex", SID)
            journal.advance(RESUME.operation_id, "claimed", "created")
            journal.begin_send(RESUME.operation_id, SID)
            self.assertEqual(backup(self.root, "fixture.sqlite3")["integrity"], "ok")
            for path in (self.root / "journal.sqlite3", self.root / "journal.sqlite3-wal",
                         self.root / "journal.sqlite3-shm", self.root / "journal.lock"):
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.root.stat().st_mode & 0o777, 0o700)
        with self.assertRaises(DispatchError):
            restore(self.root, "fixture.sqlite3")
        (self.root / "journal.sqlite3").unlink()
        self.assertEqual(restore(self.root, "fixture.sqlite3")["integrity"], "ok")
        with open_journal(self.root, SERVER) as journal:
            self.assertEqual(journal.get(RESUME.operation_id).public(recovery=True)["stage"], "unknown_send")
            self.assertIsNotNone(journal.db.execute("SELECT 1 FROM reservations").fetchone())

    def test_second_process_cannot_reserve_same_session(self):
        with open_journal(self.root, SERVER) as journal:
            journal.claim(RESUME, "codex", SID)
            journal.advance(RESUME.operation_id, "claimed", "created")
            journal.begin_send(RESUME.operation_id, SID)
            process = subprocess.run([sys.executable, "-c", """
from pathlib import Path
import sys
from omnigent_ctl.dispatch import DispatchError, Target
from omnigent_ctl.journal import open_journal
with open_journal(Path(sys.argv[1]), "https://example.invalid") as journal:
    journal.claim(Target("second", "host_fixture", "ag_fixture"), "codex", "conv_fixture")
    journal.advance("second", "claimed", "created")
    try:
        journal.begin_send("second", "conv_fixture")
    except DispatchError:
        sys.exit(0)
    sys.exit(1)
""", str(self.root)], capture_output=True, timeout=10)
            self.assertEqual(process.returncode, 0)

    def test_operation_is_not_visible_for_a_different_server(self):
        with open_journal(self.root, SERVER) as journal:
            journal.claim(TARGET, "codex", None)
        with open_journal(self.root, "https://other.example.invalid") as journal:
            self.assertIsNone(journal.get(TARGET.operation_id))
            with self.assertRaises(DispatchError):
                journal.claim(TARGET, "codex", None)
