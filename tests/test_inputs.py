import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch, MagicMock

import cu_inputs
import cu_state
import cu_supervisor


class InputArchive(IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(cu_state, "TASKS_DIR", self.root))
        self.archive = self.root / "latest_inputs"

    async def test_rotate_and_resume(self):
        old = cu_state.create_task("old")
        cu_inputs.begin(old)
        cu_inputs.record(old, "fast.h20", b"old")
        rec = cu_state.create_task("current")
        cu_inputs.begin(rec)
        cu_inputs.record(old, "slow.current", b"late")
        cu_inputs.record(rec, "fast.h20", b"a", frame_seq=3)
        await cu_inputs.finish(rec)
        rec = cu_state.load_task(rec["id"])
        cu_inputs.begin(rec)
        cu_inputs.record(rec, "zoom", "YQ==", rect=[1,2,3,4])
        await cu_inputs.finish(rec)
        folder = self.archive / rec["id"]
        self.assertEqual(list(self.archive.iterdir()), [folder])
        self.assertEqual(len(list(folder.glob("*.jpg"))), 1)
        events = [json.loads(line) for line in (folder/"index.jsonl").read_text().splitlines()]
        self.assertEqual([e["source"] for e in events], ["fast.h20","zoom"])
        self.assertEqual(events[0]["file"],events[1]["file"])
        self.assertEqual(events[0]["frame_seq"],3)
        self.assertEqual(cu_state.load_task(old["id"])["goal"], "old")
        self.assertEqual(folder.stat().st_mode & 0o077, 0)

    async def test_slow_pair(self):
        rec = cu_state.create_task("game")
        cu_inputs.begin(rec)
        http = MagicMock()
        http.post.return_value.__aenter__.return_value.status = 503
        await cu_supervisor.supervise_task(http, rec, "Yg==", "image/jpeg", "check",
            aliyun_key="private", fast_game_mode=True, previous_frame="YQ==")
        await cu_inputs.finish(rec)
        folder = self.archive / rec["id"]
        index = (folder/"index.jsonl").read_text()
        self.assertNotIn("private",index)
        self.assertEqual([(folder/json.loads(line)["file"]).read_bytes()
                          for line in index.splitlines()], [b"a",b"b"])
