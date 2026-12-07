"""Check the retry fixtures in a network-isolated runner and report CI evidence."""

from __future__ import annotations

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import socket
import sqlite3
import subprocess
from tempfile import TemporaryDirectory

from tools import retry_rehearsal as recipe


def run(*, broken_worker=False):
    interfaces = sorted(name for _, name in socket.if_nameindex())
    if interfaces != ["lo"]:
        raise ValueError("The portable retry proof requires a network namespace with loopback only.")
    with TemporaryDirectory(prefix="grace-portable-retry-") as directory:
        root = Path(directory)
        inputs, api, worker = recipe.prepare_fixtures(root, broken_worker=broken_worker)
        output = root / "proof"
        output.mkdir()
        recipe.run(inputs, output, mission_id="portable-retry", runner="portable-runner",
                   verifier="portable-readback", api_commit=api.commit, api_artifact=api.artifact_sha256,
                   worker_commit=worker.commit, worker_artifact=worker.artifact_sha256)
        evidence = recipe.effect_evidence(output)
    fixed = evidence["effects"] == recipe.EXPECTED_EFFECTS
    expected = {"control-job": 1, "retried-job": 2 if broken_worker else 1}
    return {"scope": "portable CI check", "execution_authority": False,
            "case": "broken" if broken_worker else "fixed", "network_interfaces": interfaces,
            "verdict": "verified" if fixed else "held", "matched_control": evidence["effects"] == expected,
            "recipe_sha256": recipe.trace()["recipe_sha256"],
            "sources": {"api": asdict(api), "worker": asdict(worker)}, **evidence}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=("fixed", "broken"), required=True)
    args = parser.parse_args()
    try:
        report = run(broken_worker=args.case == "broken")
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
        print(json.dumps({"case": args.case, "verdict": "held", "matched_control": False,
                          "execution_authority": False, "reason": str(error)}))
        return 2
    print(json.dumps(report, sort_keys=True))
    return 0 if report["matched_control"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
