"""Synthetic worker turns; no model calls, NAS access or private athlete data."""

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services/running-coach"))
from coach.appserver import RPCRejected
from coach.worker import Worker


class WorkerContextTests(unittest.IsolatedAsyncioTestCase):
    async def test_optional_notes_are_not_injected_and_followup_reuses_loaded_thread(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            baseline = workspace / "AGENTS.md"
            baseline.write_text("Keep training sustainable.")
            worker = Worker(root, workspace, root, "fixture")
            worker.rpc = AsyncMock()
            worker.rpc.request.side_effect = [
                {"thread": {"id": "shared-thread"}},
                {"turn": {"id": "workout-turn"}},
                {"turn": {"id": "chat-turn"}},
            ]
            worker.rpc.final_answer.return_value = '{"text":"fixture answer","images":[]}'
            try:
                for job_id, text in [("workout-fixture", "Review run"), ("chat", "Why easy?")]:
                    worker.queue.enqueue(job_id, {"text": text})
                    job = worker.queue.claim()
                    await worker.analyze(job)
                    self.assertEqual(worker.queue.job(job_id)["state"], "completed")
                    baseline.write_text("Updated essential preference.")
                    (workspace / "ATHLETE.md").write_text("Optional detail sentinel")
                calls = worker.rpc.request.call_args_list
                self.assertEqual(
                    [c.args[0] for c in calls],
                    ["thread/start", "turn/start", "turn/start"],
                )
                for call in [calls[1], calls[2]]:
                    self.assertEqual(call.args[1]["threadId"], "shared-thread")
                    self.assertNotIn("Optional detail sentinel", call.args[1]["input"][0]["text"])
                self.assertIn("Keep training sustainable.", calls[1].args[1]["input"][0]["text"])
                self.assertIn("Updated essential preference.", calls[2].args[1]["input"][0]["text"])
            finally:
                worker.queue.close()


class WorkerFollowupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "AGENTS.md").write_text("Fixture")
        (root / "chart.png").touch()
        self.worker = Worker(root, root, root, "fixture")
        self.addCleanup(self.worker.queue.close)

    async def test_enqueue_wakes_idle_worker(self):
        worker = self.worker
        worker.rpc = AsyncMock()
        waiting = asyncio.Event()
        analyzed = asyncio.Event()
        wait = worker.work_available.wait

        async def idle():
            waiting.set()
            return await wait()

        async def analyze(job):
            self.assertEqual(job["id"], "chat")
            analyzed.set()

        worker.work_available.wait = idle
        worker.analyze = analyze
        task = asyncio.create_task(worker.run())
        try:
            await asyncio.wait_for(waiting.wait(), 1)
            request = Mock(json=AsyncMock(return_value={"id": "chat", "text": "Hi"}))
            await worker.enqueue(request)
            await asyncio.wait_for(analyzed.wait(), 0.5)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_followup_steers_active_turn_and_only_original_job_gets_a_reply(self):
        worker = self.worker
        queue = worker.queue
        queue.enqueue("original", {"text": "Review my run"})
        job = queue.claim()
        steered = asyncio.Event()
        worker.rpc = AsyncMock()

        async def request(method, params, **kwargs):
            if method == "thread/start":
                return {"thread": {"id": "thread"}}
            if method == "turn/start":
                return {"turn": {"id": "active-turn"}}
            self.assertEqual(method, "turn/steer")
            self.assertEqual(params["threadId"], "thread")
            self.assertEqual(params["expectedTurnId"], "active-turn")
            self.assertEqual(params["input"][0], {"type": "text", "text": "It was hilly"})
            self.assertEqual(Path(params["input"][1]["path"]).name, "chart.png")
            steered.set()
            return {"turnId": "active-turn"}

        async def final_answer(*args):
            queue.enqueue("followup", {"text": "It was hilly", "images": ["chart.png"]})
            await asyncio.wait_for(steered.wait(), 2)
            return '{"text":"One combined reply","images":[]}'

        worker.rpc.request.side_effect = request
        worker.rpc.final_answer.side_effect = final_answer
        await worker.analyze(job)
        self.assertEqual(queue.job("followup")["state"], "absorbed")
        self.assertEqual([job["id"] for job in queue.pending_deliveries()], ["original"])

    async def test_rejected_late_message_is_queued_and_unknown_outcome_is_held(self):
        worker = self.worker
        for error, expected in [
            (RPCRejected("No active turn"), "queued"),
            (TimeoutError(), "needs_review"),
        ]:
            with self.subTest(expected=expected):
                queue = worker.queue
                queue.enqueue(expected, {"text": "Follow-up"})
                worker.rpc = AsyncMock()
                worker.rpc.request.side_effect = error
                await worker.steer_followups("thread", "finished-turn", asyncio.Event())
                self.assertEqual(queue.job(expected)["state"], expected)
                if expected == "queued":
                    self.assertIsNone(queue.claim()["turn_id"])
                    queue.absorb(expected)
