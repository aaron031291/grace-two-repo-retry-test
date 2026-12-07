"""Run the fixed duplicate-delivery recipe on two staged Python repositories."""

from __future__ import annotations

import argparse
from contextlib import closing
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys

from tools import standalone_cicd as release

RECIPE = "retry-effect-once/1"
ATTEMPTS = (
    ("retried-job", "first-delivery", 17),
    ("retried-job", "second-delivery", 0),
    ("control-job", "control-delivery", 0),
)
EXPECTED_EFFECTS = {"retried-job": 1, "control-job": 1}

PRODUCE = """import json, sys
from retry_api import deliver
print(json.dumps(deliver(sys.argv[1], sys.argv[2])))
"""
CONSUME = """import json, os, sys
from retry_worker import apply
apply(sys.argv[1], json.loads(sys.argv[2]))
os._exit(17 if sys.argv[3] == "interrupt" else 0)
"""


def _hex(value, size):
    return isinstance(value, str) and re.fullmatch(f"[0-9a-f]{{{size}}}", value) is not None


@dataclass(frozen=True)
class RetryRevision:
    commit: str
    artifact_sha256: str

    def __post_init__(self):
        if not _hex(self.commit, 40) or not _hex(self.artifact_sha256, 64):
            raise ValueError("pin a full Git commit and archive SHA-256 for each retry repository")


API = """def deliver(job_id, delivery_id):
    return {"job_id": job_id, "delivery_id": delivery_id}
"""
WORKER = """from contextlib import closing
import sqlite3

def apply(database, event):
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("CREATE TABLE IF NOT EXISTS effects (key TEXT PRIMARY KEY, job_id TEXT NOT NULL)")
        connection.execute("INSERT OR IGNORE INTO effects VALUES (?, ?)", (event["DEDUPE_FIELD"], event["job_id"]))
"""
API_BUILD = """import unittest
from retry_api import deliver

class Build(unittest.TestCase):
    def test_retry_keeps_the_job_id(self):
        first, retry = deliver("job-a", "d1"), deliver("job-a", "d2")
        self.assertEqual(first["job_id"], retry["job_id"])
        self.assertNotEqual(first["delivery_id"], retry["delivery_id"])
"""
API_READBACK = """import unittest
from retry_api import deliver

class Readback(unittest.TestCase):
    def test_distinct_job_ids(self):
        self.assertNotEqual(deliver("job-a", "d1")["job_id"], deliver("job-b", "d2")["job_id"])
"""
WORKER_TEST = """from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from retry_worker import apply

class Worker(unittest.TestCase):
    def test_effects(self):
        with TemporaryDirectory() as home:
            db = Path(home) / "effects.db"
            for job, delivery in ENVELOPES:
                apply(db, {"job_id": job, "delivery_id": delivery})
            with closing(sqlite3.connect(db)) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM effects").fetchone()[0], EXPECTED)
"""


def _fixture(root, directory, module, behavior, build, readback):
    (directory / "tests").mkdir(parents=True)
    for path, text in ((module + ".py", behavior), ("tests/test_build.py", build),
                       ("tests/test_readback.py", readback)):
        (directory / path).write_text(text, encoding="utf-8")
    env = {"PATH": os.defpath, "HOME": str(root), "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TEMPLATE_DIR": "",
           "GIT_AUTHOR_NAME": "Retry proof fixture", "GIT_AUTHOR_EMAIL": "proof@example.invalid",
           "GIT_COMMITTER_NAME": "Retry proof fixture", "GIT_COMMITTER_EMAIL": "proof@example.invalid",
           "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z"}

    def git(*args):
        return subprocess.check_output(["git", "-c", f"core.hooksPath={os.devnull}", *args], cwd=directory,
                                       env=env, text=True, timeout=10).strip()

    git("init", "-q")
    git("add", ".")
    git("commit", "-qm", "Pinned retry behavior")
    commit = git("rev-parse", "HEAD")
    return RetryRevision(commit, release.digest(release.snapshot(directory, commit, root)))


def _worker_test(envelopes, count):
    return WORKER_TEST.replace("ENVELOPES", repr(envelopes)).replace("EXPECTED", str(count))


def prepare_fixtures(root, *, broken_worker=False):
    inputs = root / "inputs"
    api = _fixture(root, inputs / "api", "retry_api", API, API_BUILD, API_READBACK)
    key = "delivery_id" if broken_worker else "job_id"
    worker = _fixture(root, inputs / "worker", "retry_worker", WORKER.replace("DEDUPE_FIELD", key),
                      _worker_test((("job-a", "d1"), ("job-a", "d1")), 1),
                      _worker_test((("job-a", "d1"), ("job-b", "d2")), 2))
    return inputs, api, worker


def effect_evidence(workspace):
    """Read the isolated workload database without executing fixture code."""
    path = workspace / "effects.sqlite3"
    if path.is_symlink() or not path.is_file():
        raise release.Blocked("Missing regular retry evidence file effects.sqlite3.")
    with path.open("rb") as stream:
        database = stream.read(1024 * 1024 + 1)
    if not 0 < len(database) <= 1024 * 1024:
        raise release.Blocked("Retry effects database is empty or exceeds the byte limit.")
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.deserialize(database)
        connection.execute("PRAGMA trusted_schema=OFF")
        connection.execute("PRAGMA query_only=ON")
        counts = dict(connection.execute(
            "SELECT job_id, COUNT(*) FROM effects GROUP BY job_id ORDER BY job_id LIMIT 3"))
    if any(not isinstance(job, str) or not 0 < len(job) <= 100 for job in counts):
        raise release.Blocked("The durable effects do not contain readable logical job identities.")
    return {"effects_sha256": release.digest(database), "effects": counts}


def trace():
    return {"recipe": RECIPE, "recipe_sha256": release.digest(Path(__file__).read_bytes()),
            "attempts": [list(attempt) for attempt in ATTEMPTS]}


def stage(root, role, commit, archive_sha256, mission_id, runner, verifier, output):
    repository = "retry-" + role
    workspace = output / role
    checked = release.check(root / role, commit, workspace, intent=mission_id, owner=repository,
                            builder=runner, test="test_build.py", probe="test_readback.py")
    if checked["artifact"] != archive_sha256 or checked["check"]["result"] != "pass":
        raise release.Blocked(f"{role} check disagreed with the pinned artifact or failed")
    checked_pin = release.digest((workspace / "checked.json").read_bytes())
    release.stage(workspace, checked_pin, approver="retry-stage-approver")
    result = release.verify(workspace, checked_pin, verifier=verifier, probe="test_readback.py")
    if result["verdict"] != "verified":
        raise release.Blocked(f"{role} failed its standalone readback")
    return workspace / release.TARGET, checked["tree"]


def run(inputs, output, *, mission_id, runner, verifier, api_commit, api_artifact, worker_commit, worker_artifact):
    api, api_tree = stage(inputs, "api", api_commit, api_artifact, mission_id, runner, verifier, output)
    worker, worker_tree = stage(inputs, "worker", worker_commit, worker_artifact, mission_id, runner, verifier, output)
    database = output / "effects.sqlite3"
    if database.exists():
        raise release.Blocked("retry rehearsal needs a fresh effects database")
    for job, delivery, expected_status in ATTEMPTS:
        envelope = subprocess.check_output([sys.executable, "-B", "-c", PRODUCE, job, delivery],
                                           cwd=api, timeout=10, text=True)
        event = json.loads(envelope)
        if event != {"job_id": job, "delivery_id": delivery}:
            raise release.Blocked("API changed the pinned job or delivery identity")
        mode = "interrupt" if expected_status == 17 else "ack"
        actual = subprocess.run([sys.executable, "-B", "-c", CONSUME, str(database), envelope, mode],
                                cwd=worker, timeout=10)
        if actual.returncode != expected_status:
            raise release.Blocked(f"worker returned {actual.returncode} during {delivery}, expected {expected_status}")
    if (release.manifest(api), release.manifest(worker)) != (api_tree, worker_tree):
        raise release.Blocked("retry rehearsal changed the staged source trees")
    (output / "retry.json").write_bytes(release.encode(trace()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", type=Path)
    parser.add_argument("output", type=Path)
    for name in ("mission_id", "runner", "verifier", "api_commit", "api_artifact", "worker_commit", "worker_artifact"):
        parser.add_argument(name)
    run(**vars(parser.parse_args()))


if __name__ == "__main__":
    main()
