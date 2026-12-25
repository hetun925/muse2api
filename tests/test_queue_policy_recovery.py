"""Offline regression for corrupted queue settings and resilient store/task loading."""
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

os.environ.setdefault("MUSE2API_HOME", tempfile.mkdtemp(prefix="m2a-qp-"))
os.environ.setdefault("MUSE2API_KEY", "test-only")

from generation_timing import QueuePolicy, QueueSettings, ValidationError
from store import Store


with tempfile.TemporaryDirectory() as home:
    qpath = Path(home) / "generation-queue.json"
    qpath.write_text("{not valid json", encoding="utf-8")
    policy = QueuePolicy(str(qpath))
    assert policy.settings()["queue_timeout"] == 3600
    backups = list(qpath.parent.glob("generation-queue.json.corrupt*"))
    assert len(backups) == 1 and backups[0].read_text(encoding="utf-8") == "{not valid json"

    qpath.write_text('{"queue_timeout": 99999999}', encoding="utf-8")
    assert QueuePolicy(str(qpath)).settings()["queue_timeout"] == 3600
    qpath.write_text('{"queue_timeout": -5}', encoding="utf-8")
    assert QueuePolicy(str(qpath)).settings()["queue_timeout"] == 3600
    qpath.write_text('{"queue_timeout": "bad", "extra": 1}', encoding="utf-8")
    assert QueuePolicy(str(qpath)).settings()["queue_timeout"] == 3600

    policy.save(QueueSettings(queue_timeout=0))
    assert json.loads(qpath.read_text(encoding="utf-8")) == {"queue_timeout": 0}
    assert QueuePolicy(str(qpath)).settings()["queue_timeout"] == 0
    try:
        policy.save({"queue_timeout": -1})
        raise AssertionError("negative queue_timeout must be rejected")
    except ValidationError:
        pass
    assert QueuePolicy(str(qpath)).settings()["queue_timeout"] == 0

    cfg = SimpleNamespace(accounts_file=str(Path(home) / "accounts.json"),
                          tasks_file=str(Path(home) / "tasks.json"))
    Path(cfg.accounts_file).write_text("corrupted!", encoding="utf-8")
    Path(cfg.tasks_file).write_text('["not", "a", "dict"]', encoding="utf-8")
    store = Store(cfg)
    assert store.accounts == [] and store.tasks == {}
    assert list(Path(home).glob("accounts.json.corrupt-*")), "corrupted accounts file must be backed up"
    assert list(Path(home).glob("tasks.json.corrupt-*")), "corrupted tasks file must be backed up"

print("PASS: queue policy corruption recovery, validation and store JSON resilience")
