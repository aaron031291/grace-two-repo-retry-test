"""Manually operated, trusted-source release rehearsal. No production deploy path."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time


SCHEMA = "grace.release.rehearsal/1"
TARGET = "disposable-staging"
CAP = 64 * 1024 * 1024
SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
TEST = re.compile(r"test_[a-zA-Z0-9_]+\.py")
OWNER = re.compile(r"[a-zA-Z0-9_.:-]{1,100}")


class Blocked(ValueError):
    pass


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encode(row):
    return json.dumps(row, sort_keys=True, separators=(",", ":")).encode()


def run(command, cwd, *, home, binary=False):
    # The caller must supply a disposable machine/container. This is not an OS sandbox.
    env = {"PATH": os.defpath, "HOME": str(home), "LC_ALL": "C",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1"}
    with tempfile.TemporaryFile() as output:
        started = time.monotonic()
        result = subprocess.run(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                stdout=output, stderr=subprocess.DEVNULL if binary else subprocess.STDOUT, timeout=120)
        elapsed = round((time.monotonic() - started) * 1000)
        size = output.tell()
        if size > CAP:
            raise Blocked("output exceeds rehearsal limit")
        output.seek(0)
        return result.returncode, output.read(), elapsed


def snapshot(repo, commit, home):
    if not SHA.fullmatch(commit):
        raise Blocked("supply the exact Git commit, not a branch name")
    git = shutil.which("git", path=os.defpath)
    if not git:
        raise Blocked("local Git executable not found")
    command = [git, "--no-replace-objects", "-c", "core.hooksPath=/dev/null"]
    result, actual, _ = run([*command, "rev-parse", "--verify", commit + "^{commit}"], repo, home=home)
    if result or actual.decode().strip() != commit:
        raise Blocked("exact commit was not found")
    result, archive, _ = run([*command, "archive", "--format=tar", commit], repo, home=home, binary=True)
    if result:
        raise Blocked("could not archive the exact commit")
    return archive


def unpack(archive, destination):
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as stream:
        for member in stream:
            name = PurePosixPath(member.name)
            if name.is_absolute() or not name.parts or any(
                p in {"..", ".git"} or "\\" in p for p in name.parts
            ):
                raise Blocked("unsupported archive path")
            target = destination.joinpath(*name.parts)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isreg():
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("xb") as dest, stream.extractfile(member) as source:
                    shutil.copyfileobj(source, dest)
                target.chmod(0o755 if member.mode & 0o111 else 0o644)
            else:
                raise Blocked("release archive must not contain links or special files")


def manifest(root):
    rows = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise Blocked("staging contains a link or special file")
        if path.is_file():
            if path.stat().st_size > CAP:
                raise Blocked("file exceeds rehearsal limit")
            rows[path.relative_to(root).as_posix()] = [
                digest(path.read_bytes()), bool(path.stat().st_mode & 0o111)]
    return digest(encode(rows))


def suite(root, test, home):
    if not TEST.fullmatch(test) or not (root / "tests" / test).is_file():
        raise Blocked("required test is missing or invalid")
    code, output, elapsed = run(
        [sys.executable, "-B", "-E", "-s", "-m", "unittest", "discover",
         "-s", "tests", "-p", test], root, home=home,
    )
    found = re.findall(rb"(?m)^Ran ([0-9]+) tests? in ", output)
    count = int(found[-1]) if found else 0
    passed = code == 0 and count > 0 and bool(re.search(rb"(?m)^OK\s*$", output))
    return {"test": test, "result": "pass" if passed else "fail", "tests": count,
            "work_ms": elapsed, "output_sha256": digest(output)}, output


def check(repo, commit, workspace, *, intent, owner, builder, test, probe):
    if not all(OWNER.fullmatch(value) for value in (intent, owner, builder)):
        raise Blocked("declare intent, domain/pillar ownership key and builder")
    if not TEST.fullmatch(probe) or probe == test:
        raise Blocked("declare a different independent readback test before testing")
    workspace.mkdir(mode=0o700, parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        archive = snapshot(repo, commit, home)
        root = home / "source"
        root.mkdir()
        unpack(archive, root)
        if not (root / "tests" / probe).is_file():
            raise Blocked("required readback test is missing")
        before = manifest(root)
        result, output = suite(root, test, home)
        if manifest(root) != before:
            raise Blocked("required suite changed the build under test")
    receipt = {"schema": SCHEMA, "stage": "checked", "intent": intent, "owner": owner,
               "builder": builder, "commit": commit, "artifact": digest(archive),
               "tree": before, "check": result, "probe": probe,
               "runner_python": sys.version.split()[0], "promotion_authority": False}
    (workspace / "artifact.tar").write_bytes(archive)
    (workspace / "check.log").write_bytes(output)
    (workspace / "checked.json").write_bytes(encode(receipt))
    return receipt


def checked(workspace, expected):
    raw = (workspace / "checked.json").read_bytes()
    if not re.fullmatch(r"[0-9a-f]{64}", expected) or digest(raw) != expected:
        raise Blocked("checked receipt is not the one approved")
    row = json.loads(raw)
    if row["schema"] != SCHEMA or row["stage"] != "checked" or row["check"]["result"] != "pass":
        raise Blocked("required check did not pass")
    if not row["check"]["tests"] or digest((workspace / "check.log").read_bytes()) != row["check"]["output_sha256"]:
        raise Blocked("required check output is missing or mismatched")
    archive = (workspace / "artifact.tar").read_bytes()
    if digest(archive) != row["artifact"]:
        raise Blocked("artifact digest does not match checked receipt")
    return row, archive


def stage(workspace, expected, *, approver):
    row, archive = checked(workspace, expected)
    if not OWNER.fullmatch(approver) or approver == row["builder"]:
        raise Blocked("staging requires a distinct approver")
    staging = workspace / TARGET
    staging.mkdir(mode=0o700, exist_ok=False)
    unpack(archive, staging)
    if manifest(staging) != row["tree"]:
        raise Blocked("staged files do not match checked build")
    receipt = {"schema": SCHEMA, "stage": "staged", "target": TARGET, "approver": approver,
               "checked_sha256": expected, "artifact": row["artifact"], "commit": row["commit"]}
    (workspace / "staged.json").write_bytes(encode(receipt))
    return receipt


def verify(workspace, expected, *, verifier, probe):
    row, _ = checked(workspace, expected)
    staged = json.loads((workspace / "staged.json").read_bytes())
    if any(staged.get(k) != v for k, v in {
        "schema": SCHEMA, "stage": "staged", "target": TARGET, "checked_sha256": expected,
        "artifact": row["artifact"], "commit": row["commit"],
    }.items()):
        raise Blocked("staging receipt refers to a different release")
    approver = staged.get("approver")
    if (not isinstance(approver, str) or not OWNER.fullmatch(approver) or approver == row["builder"]
            or not OWNER.fullmatch(verifier) or verifier in {row["builder"], approver}
            or probe != row["probe"] or probe == row["check"]["test"]):
        raise Blocked("requires a separate verifier and a different behavior check")
    root = workspace / TARGET
    if root.is_symlink() or not root.is_dir() or manifest(root) != row["tree"]:
        raise Blocked("actual staging files do not match the checked artifact")
    with tempfile.TemporaryDirectory() as home:
        result, output = suite(root, probe, Path(home))
    if manifest(root) != row["tree"]:
        raise Blocked("staging changed while being verified")
    receipt = {"schema": SCHEMA, "stage": "readback", "target": TARGET, "verifier": verifier,
               "commit": row["commit"], "artifact": row["artifact"], "checked_sha256": expected,
               "staged_sha256": digest(encode(staged)), "result": result,
               "verdict": "verified" if result["result"] == "pass" else "failed",
               "promotion_authority": False}
    (workspace / "readback.log").write_bytes(output)
    (workspace / "readback.json").write_bytes(encode(receipt))
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="phase", required=True)
    build = commands.add_parser("check")
    build.add_argument("repo", type=Path)
    build.add_argument("commit")
    build.add_argument("workspace", type=Path)
    for key in ("intent", "owner", "builder", "test", "probe"):
        build.add_argument("--" + key, required=True)
    for phase, role in (("stage", "approver"), ("verify", "verifier")):
        cmd = commands.add_parser(phase)
        cmd.add_argument("workspace", type=Path)
        cmd.add_argument("expected")
        cmd.add_argument("--" + role, required=True)
        if phase == "verify":
            cmd.add_argument("--probe", required=True)
    args = vars(parser.parse_args())
    phase = args.pop("phase")
    try:
        receipt = {"check": check, "stage": stage, "verify": verify}[phase](**args)
    except (Blocked, OSError, ValueError, KeyError, TypeError, tarfile.TarError,
            subprocess.SubprocessError) as exc:
        print(json.dumps({"phase": phase, "verdict": "blocked", "reason": str(exc)}))
        return 2
    print(json.dumps(receipt))
    return int(receipt.get("verdict") == "failed" or receipt.get("check", {}).get("result") == "fail")


if __name__ == "__main__":
    sys.exit(main())
