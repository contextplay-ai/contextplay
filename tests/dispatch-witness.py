"""Interrupt a disposable dispatch process between remote and local commits."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from time import monotonic, sleep

import yaml


def check(config: Path) -> None:
    """Hold a local read lock until PostgreSQL confirms the reservation, then kill the writer."""
    policy = yaml.safe_load(config.read_text())
    pg = policy["postgres"]
    position, = Path(pg["witness_dir"]).glob("*.sqlite3")
    cli = [Path("target/debug/contextplay-dispatch").resolve(), "--config", config]
    query = ["psql", "-XAtw", "-h", pg["socket_dir"], "-U", pg["user"], "-p", str(pg["port"]),
             "-d", pg["dbname"], "-c",
             "SELECT count(*) FROM contextplay_dispatch.attempts WHERE run_id='between-commits'"]
    reserve = json.dumps({
        "op": "reserve", "run_id": "between-commits", "run_digest": "1" * 64,
        "scope": "prompt", "arm": "candidate", "step": "title", "visit": 1,
        "max_input_tokens": 16, "max_output_tokens": 8, "request_digest": "2" * 64, "request_bytes": 128,
        **{key: policy[key] for key in ("provider", "model", "endpoint")},
    })
    env = {policy["reconcile_key_env"]: os.environ[policy["reconcile_key_env"]]}
    with closing(sqlite3.connect(position, timeout=3)) as db:
        db.execute("BEGIN")
        prior = db.execute("SELECT generation, nonce FROM position").fetchone()
        with subprocess.Popen(cli, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
            try:
                assert child.stdin and child.stdout
                child.stdin.write(reserve)
                child.stdin.close()
                deadline = monotonic() + 4
                while subprocess.check_output(query, text=True, timeout=3).strip() != "1":
                    assert monotonic() < deadline and child.poll() is None
                    sleep(0.01)
                assert child.poll() is None
                child.kill()
                assert child.wait(timeout=3) < 0 and child.stdout.read() == ""
            finally:
                if child.poll() is None:
                    child.kill()
        db.rollback()
        assert db.execute("SELECT generation, nonce FROM position").fetchone() == prior
        duplicate = subprocess.run(cli, input=reserve, env=env, text=True, capture_output=True, timeout=8)
        assert duplicate.returncode == 2
        assert json.loads(duplicate.stdout) == {"ok": False, "code": "DISPATCH_BLOCKED"}
        generation, nonce = db.execute("SELECT generation, nonce FROM position").fetchone()
        assert generation > prior[0] and nonce != prior[1]
        db.execute("UPDATE position SET nonce='00000000-0000-4000-8000-000000000000'")
        db.commit()
        status = json.dumps({"op": "status", "run_id": "between-commits"})
        mismatch = subprocess.run(cli, input=status, env=env, text=True, capture_output=True, timeout=8)
        assert mismatch.returncode == 2
        assert json.loads(mismatch.stdout) == {"ok": False, "code": "STORAGE_ERROR"}
        db.execute("UPDATE position SET nonce=?", (nonce,))
        db.commit()
        result = json.loads(subprocess.check_output(cli, input=status, env=env, text=True, timeout=8))
        assert len(result["attempts"]) == 1 and result["attempts"][0]["state"] == "pending"
        assert result["totals"]["attempts"] == 20
        assert subprocess.check_output(query, text=True, timeout=3).strip() == "1"
    logging.info("Witness interruption passed with one held intent, no permit and a rejected nonce mismatch")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    check(Path(sys.argv[1]))
