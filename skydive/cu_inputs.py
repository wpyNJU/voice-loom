"""Private, latest-task-only image trace. One FIFO writer orders rotation and frames."""
import asyncio
import base64
import hashlib
import json
import logging
import re
import shutil
import time
from concurrent.futures import ThreadPoolExecutor

import cu_state

_writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cu-inputs")
_owner = None


def _rotate(folder):
    root = folder.parent
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.is_symlink() or folder.is_symlink():
        raise OSError("Unsafe input trace path")
    for old in root.iterdir():
        if old != folder and re.fullmatch(r"cu_\d+_[0-9a-f]{6}", old.name) and old.is_dir():
            shutil.rmtree(old)
    folder.mkdir(mode=0o700, exist_ok=True)


def begin(rec):
    global _owner
    _owner = None
    if not re.fullmatch(r"cu_\d+_[0-9a-f]{6}", rec["id"]):
        raise ValueError("Invalid task ID")
    folder = cu_state.TASKS_DIR / "latest_inputs" / rec["id"]
    _owner = (rec, folder, _writer.submit(_rotate, folder))


def _store(folder, ready, image, event):
    try:
        ready.result()
        raw = image if isinstance(image, bytes) else base64.b64decode(image, validate=True)
        ext = ".png" if raw.startswith(b"\x89PNG") else ".jpg"
        path = folder / (hashlib.sha256(raw).hexdigest() + ext)
        if not path.exists():
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(raw)
            tmp.replace(path)
        event["file"] = path.name
        with (folder / "index.jsonl").open("a", encoding="utf-8") as out:
            out.write(json.dumps(event, ensure_ascii=False) + "\n")
    except Exception:
        logging.exception("Unable to save local CU input")


def record(rec, source, image, **meta):
    if not image or not _owner or _owner[0] is not rec:
        return
    _, folder, ready = _owner
    event = dict(ts=time.time(), step=rec.get("step", 0), goal_version=rec.get("goal_version", 1),
                 source=source, **meta)
    _writer.submit(_store, folder, ready, image, event)


async def finish(rec):
    global _owner
    if _owner and _owner[0] is rec:
        ready = _owner[2]
        _owner = None
        await asyncio.wrap_future(_writer.submit(ready.result))
