"""Exercise the team key operator protocol and backup scrub across rewrap."""

from __future__ import annotations

import base64
from contextlib import closing
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import runpy
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import yaml

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

from team_keys import (  # noqa: E402
    MAX_ENVELOPE_BYTES, MAX_EPOCH, KeyIdentity, publish, read_envelope,
)
from team_recovery import checkpoint, reconcile_sqlite, stage_snapshots, tenant_keys  # noqa: E402


class TeamKeyTests(unittest.TestCase):
    """Use disposable keys, operator files and encrypted recovery snapshots."""

    def setUp(self) -> None:
        """Assign independent secrets and an isolated operator directory."""
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)
        self.initial = self.work / "initial.json"
        self.rotated = self.work / "rotated.json"
        self.dek = os.urandom(32)
        self.kek = os.urandom(32)
        self.new_kek = os.urandom(32)
        self.identity = KeyIdentity("sandbox", "studio", "région", "v1", 1)
        self.env = {
            name: base64.b64encode(secret).decode("ascii")
            for name, secret in {"DEK": self.dek, "KEK1": self.kek, "KEK2": self.new_kek}.items()
        }

    def cli(self, *arguments: str | Path, ok: bool = True) -> dict[str, str | int]:
        """Verify that the subprocess returns only safe metadata on success."""
        process = subprocess.run(
            [sys.executable, SCRIPTS / "team_keys.py", *arguments], capture_output=True, text=True,
            cwd=self.work, env={**os.environ, **self.env}, timeout=10, check=False,
        )
        for secret in self.env.values():
            self.assertNotIn(secret, process.stdout + process.stderr)
        if ok:
            self.assertEqual(process.returncode, 0, process.stderr)
            self.assertEqual(process.stderr, "")
            info = json.loads(process.stdout)
            self.assertEqual(info.keys(), {"sha256", "key_id", "epoch"})
            return info
        self.assertNotEqual(process.returncode, 0, process.stdout)
        self.assertEqual(process.stdout, "")
        self.assertIn("Team key operation refused", process.stderr)
        return {}

    def init_envelope(self, *arguments: str) -> str:
        """Initialize a test envelope and verify file publication metadata."""
        info = self.cli(
            "init", "--tenant", self.identity.tenant, "--project", self.identity.project,
            "--region", self.identity.region, "--key-id", self.identity.key_id,
            "--key-env", "KEK1", "--output", self.initial, *arguments,
        )
        self.assertEqual(stat.S_IMODE(self.initial.stat().st_mode), 0o600)
        self.assertEqual(info["epoch"], 1)
        digest = hashlib.sha256(self.initial.read_bytes()).hexdigest()
        self.assertEqual(info["sha256"], digest)
        return digest

    def rewrap(self, digest: str, key_id: str = "v2", new_env: str = "KEK2",
               output: Path | None = None, ok: bool = True) -> dict[str, str | int]:
        """Rotate the envelope through the operator entry point."""
        return self.cli(
            "rewrap", "--input", self.initial, "--sha256", digest, "--key-env", "KEK1",
            "--new-key-id", key_id, "--new-key-env", new_env,
            "--output", output or self.rotated, ok=ok,
        )

    def test_import_rewrap_and_refusals(self) -> None:
        """A rewrap preserves the import and authenticates its updated identity."""
        digest = self.init_envelope("--import-key-env", "DEK")
        source = self.initial.read_bytes()
        wrapped = base64.b64decode(json.loads(source)["wrapped_key"], validate=True)
        aad = '["contextplay.team-key.v1","sandbox","studio","région","v1",1]'.encode()
        self.assertEqual(AESGCM(self.kek).decrypt(wrapped[:12], wrapped[12:], aad), self.dek)

        self.rewrap("0" * 64, ok=False)
        self.rewrap(digest, key_id="v1", ok=False)
        self.rewrap(digest, new_env="KEK1", ok=False)
        self.rewrap(digest, new_env="DEK", ok=False)
        self.rewrap(digest, output=self.initial, ok=False)
        self.assertFalse(self.rotated.exists())
        metadata = self.rewrap(digest)
        self.assertEqual(self.initial.read_bytes(), source)
        self.assertEqual(metadata["epoch"], 2)
        self.assertEqual(metadata["key_id"], "v2")
        current = self.rotated.read_bytes()
        new_digest = hashlib.sha256(current).hexdigest()
        new_identity = replace(self.identity, epoch=2, key_id="v2")
        self.assertEqual(metadata["sha256"], new_digest)
        self.assertEqual(read_envelope(self.rotated, new_digest, self.new_kek, new_identity)[1], self.dek)
        with self.assertRaisesRegex(ValueError, "authenticate"):
            read_envelope(self.rotated, new_digest, self.kek, new_identity)
        self.rewrap(digest, ok=False)
        self.assertEqual(self.rotated.read_bytes(), current)

    def test_generated_key(self) -> None:
        """Initialization defaults to an independently generated DEK."""
        digest = self.init_envelope()
        identity, dek = read_envelope(self.initial, digest, self.kek)
        self.assertEqual(identity, self.identity)
        self.assertEqual(len(dek), 32)
        self.assertNotIn(dek, (self.dek, self.kek))

    def test_file_validation(self) -> None:
        """Deny each scope mismatch and malformed or unauthenticated file."""
        digest = self.init_envelope("--import-key-env", "DEK")
        for field, value in [
            ("tenant", "other"), ("project", "other"), ("region", "other"), ("epoch", 2), ("key_id", "v2"),
        ]:
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "identity"):
                read_envelope(self.initial, digest, self.kek, replace(self.identity, **{field: value}))
        raw = self.initial.read_bytes()
        fields = json.loads(raw)
        invalid = [
            raw + b" ", b" " * (MAX_ENVELOPE_BYTES + 1), b"{\"format\":1," + raw[1:],
            json.dumps({**fields, "secret": "unexpected"}).encode(),
            json.dumps({**fields, "epoch": MAX_EPOCH + 1}).encode(),
            json.dumps({**fields, "format": True}).encode(),
            json.dumps({**fields, "wrapped_key": fields["wrapped_key"] + "="}).encode(),
            json.dumps({**fields, "tenant": "other"}).encode(),
        ]
        for index, value in enumerate(invalid):
            self.rotated.write_bytes(value)
            candidate_digest = digest if index == 0 else hashlib.sha256(value).hexdigest()
            with self.subTest(index=index), self.assertRaises(ValueError):
                read_envelope(self.rotated, candidate_digest, self.kek)
        self.rotated.unlink()
        self.rotated.symlink_to(self.initial)
        with self.assertRaisesRegex(ValueError, "read team key envelope"):
            read_envelope(self.rotated, digest, self.kek)

    def test_epoch_overflow(self) -> None:
        """Refuse rotation once another epoch cannot be represented."""
        digest = publish(self.initial, replace(self.identity, epoch=MAX_EPOCH), self.dek, self.kek)
        self.rewrap(digest, ok=False)
        self.assertFalse(self.rotated.exists())

    def test_recovery_yaml_typed_fields(self) -> None:
        """Use YAML strings for operator identities and a typed integer for the epoch."""
        identity = KeyIdentity("7", "studio", "no", "on", 1)
        digest = publish(self.initial, identity, self.dek, self.kek)
        team = self.work / "team.yaml"
        settings = (
            "region: no\ntenants:\n- name: 7\n  key_env: null\n  envelope:\n"
            "    path: initial.json\n    key_env: KEK1\n    key_id: on\n"
            f"    epoch: 0x1\n    sha256: {digest}\n"
        )
        team.write_text(settings)
        scope = '["7","studio"]'
        with patch.dict(os.environ, self.env):
            self.assertEqual(tenant_keys(team, {scope}), {scope: self.dek})
        for invalid in (
            settings.replace("epoch: 0x1", 'epoch: "1"'),
            settings.replace("epoch: 0x1", "epoch: !!str 1"),
            settings.replace("key_id: on", "key_id: on\n    key_id: on"),
        ):
            team.write_text(invalid)
            with patch.dict(os.environ, self.env), self.assertRaises(ValueError):
                tenant_keys(team, {scope})

    def test_recovery_postgres_environment(self) -> None:
        """Pass PostgreSQL tools their own settings while keeping app credentials private."""
        backup = runpy.run_path(str(SCRIPTS / "team-backup.py"))
        archive = self.work / "archive"
        objects = self.work / "objects"
        checkpoint_path = self.work / "deletion.json"
        restore = self.work / "restore"
        objects.mkdir()
        authority = str(uuid4())
        deletion_key, backup_key = os.urandom(32), os.urandom(32)
        registry = json.dumps({"projects": [], "tombstones": [], "cursor": 0})
        connection = {
            "PATH": os.defpath, "HOME": str(self.work), "PGHOST": str(self.work / "socket"),
            "PGDATABASE": "recovery", "PGUSER": "operator", "PGPASSWORD": "libpq-secret",
            "PGSERVICEFILE": str(self.work / "pg_service.conf"), "LC_ALL": "C",
        }
        private = {
            **self.env, "UNRELATED_PROJECT_KEK": self.env["KEK1"], "APP_SIGNING_KEY": self.env["DEK"],
            "CONTEXTPLAY_BACKUP_KEY": self.env["KEK1"], "CONTEXTPLAY_DELETION_KEY": self.env["KEK2"],
            "CONTEXTPLAY_DB_URL": "project-private-connection",
            "CONTEXTPLAY_PLACEMENT_SEED": self.env["DEK"],
        }
        run_tools: list[str] = []

        def psql(argv: list[str], *, env: dict[str, str], **kwargs: object) -> str:
            """Simulate read-only psql queries while inspecting the explicit child environment."""
            self.assertEqual(argv[0], "psql")
            self.assertEqual(env, connection)
            return "0\n" if "pg_tables" in argv[-1] else registry

        def run(argv: list[str | Path], *, env: dict[str, str], **kwargs: object) -> None:
            """Simulate PostgreSQL tools that publish and consume the archive."""
            self.assertEqual(env, connection)
            run_tools.append(str(argv[0]))
            if argv[0] == "pg_dump":
                Path(argv[-1]).write_bytes(b"disposable archive")

        with (
            patch.dict(os.environ, {**connection, **private}, clear=True),
            patch("subprocess.check_output", side_effect=psql) as queries,
            patch("subprocess.run", side_effect=run),
        ):
            backup["snapshot"](archive, objects, backup_key, authority)
            expected = checkpoint(checkpoint_path, authority, deletion_key)
            backup["restore"](
                archive, restore, backup_key, authority, checkpoint_path, expected,
                deletion_key, self.work / "team.yaml",
            )
        self.assertEqual(run_tools, ["pg_dump", "pg_restore", "psql"])
        # Before each of two backup snapshots and the checkpoint, the legacy
        # registry needs a schema check. Each call uses the same restricted env.
        statements = [call.args[0][-1] for call in queries.call_args_list]
        self.assertEqual(len(statements), 8)
        for index in (0, 2, 4):
            self.assertIn("pg_catalog.pg_tables", statements[index])
            self.assertIn("'cp_placement_anchors','cp_placement_history'", statements[index])
            self.assertIn("cp_projects", statements[index + 1])
            self.assertNotIn("cp_placement_anchors", statements[index + 1])
        self.assertIn("pg_tables", statements[6])
        self.assertIn("cp_projects", statements[7])

    def test_recovery_scrubs_pre_rotation_backup(self) -> None:
        """Recover an affected legacy snapshot using the current wrapped DEK."""
        digest = self.init_envelope("--import-key-env", "DEK")
        current = self.rewrap(digest)
        team = self.work / "config/team.yaml"
        team.parent.mkdir()
        team.write_text(yaml.safe_dump({
            "region": self.identity.region,
            "tenants": [{"name": "sandbox", "envelope": {
                **current, "path": "../rotated.json", "key_env": "KEK2",
            }}],
        }))

        scope = '["sandbox","studio"]'
        identity = str(uuid4())
        db = self.work / "sample.db"
        reconcile_sqlite(db, "studio", [])
        with closing(sqlite3.connect(db)) as connection, connection:
            connection.executemany("INSERT INTO platform_objects VALUES (?, ?, ?, ?, ?)", [
                ("studio", "removed", "payload", "bad", "{}"),
                ("studio", "retained", "payload", "good", "{}"),
            ])
        source = self.work / "backup"
        source.mkdir()
        volume = self.work / "restore"
        volume.mkdir()
        nonce = os.urandom(12)
        ciphertext = nonce + AESGCM(self.dek).encrypt(nonce, db.read_bytes(), f"{scope}:{identity}".encode())
        (source / identity).write_bytes(ciphertext)
        with patch.dict(os.environ, self.env):
            replacements = stage_snapshots(
                source, volume, {"projects": [[scope, identity]]},
                {"tombstones": [[scope, "removed", "eraser", "a" * 64, 100]]},
                team, {identity: hashlib.sha256(ciphertext).hexdigest()},
            )
            self.assertNotIn("KEK2", os.environ)
        replacement = replacements[scope]
        self.assertNotEqual(replacement, identity)
        encrypted = (volume / replacement).read_bytes()
        db.write_bytes(AESGCM(self.dek).decrypt(encrypted[:12], encrypted[12:], f"{scope}:{replacement}".encode()))
        with closing(sqlite3.connect(db)) as connection:
            self.assertEqual(connection.execute("SELECT id FROM platform_objects ORDER BY id").fetchall(),
                             [("good",), ("removed",)])

        with patch.dict(os.environ, self.env), self.assertRaisesRegex(ValueError, "identity"):
            tenant_keys(team, {'["sandbox","other"]'})
        team.write_text(yaml.safe_dump({"tenants": [{"name": "sandbox", "key_env": "DEK"}]}))
        with patch.dict(os.environ, self.env):
            self.assertEqual(tenant_keys(team, {scope}), {scope: self.dek})


if __name__ == "__main__":
    unittest.main()
