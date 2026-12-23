"""Exercise pilot configuration and secret generation without a Docker daemon."""

from pathlib import Path
import base64
import json
import os
import re
import runpy
import shutil
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import Any
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

import yaml

from configure import configure

DEPLOY = Path(__file__).resolve().parent
ROOT = DEPLOY.parent
AUTHORITY = "6bb5554f-6c5a-4a12-9d96-a22dee64584b"
OBJECT = "0b0f1a52-6a1c-4d0a-9d5e-6c3f5f0d2a11"


class DeploymentTests(unittest.TestCase):
    """Verify the generated policy and least-privilege deployment wiring."""

    def test_embedded_workspace(self) -> None:
        """Check every compile-time starter asset reaches the Rust compiler stage."""
        compiler = (DEPLOY / "Dockerfile").read_text().split("RUN cargo build", 1)[0]
        for command in ("COPY config.yaml ./", "COPY workflows ./workflows", "COPY web/dist ./web/dist"):
            self.assertIn(command, compiler.splitlines())

    def test_config(self) -> None:
        """The container config preserves the replay fixtures and requires attestation."""
        with TemporaryDirectory() as directory:
            target = Path(directory) / "config.yaml"
            configure(ROOT / "config.yaml", target)
            generated = yaml.safe_load(target.read_text())
        original = yaml.safe_load((ROOT / "config.yaml").read_text())
        self.assertEqual(generated["datasets"], original["datasets"])
        self.assertEqual(generated["platform"]["workflows"], original["platform"]["workflows"])
        self.assertFalse(generated["platform"]["allow_ollama"])
        self.assertEqual(generated["worker"]["attestation"], "/run/seals/worker.json")
        self.assertEqual(generated["worker"]["verify_key_env"], "CONTEXTPLAY_WORKER_PUBLIC_KEY")

    def test_compose_and_credentials(self) -> None:
        """The rendered stack exposes only ingress and mounts compartmentalized secrets."""
        with TemporaryDirectory() as directory:
            state = Path(directory) / "state"
            command = [sys.executable, str(DEPLOY / "prepare.py"), str(state)]
            subprocess.run(command, check=True)
            secrets = state / "secrets"
            self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(secrets.stat().st_mode), 0o700)
            entries = {item.name: item.read_text().strip() for item in secrets.iterdir()}
            self.assertEqual(len(entries), len(set(entries.values())))
            self.assertEqual(len(base64.b64decode(entries["CONTEXTPLAY_SANDBOX_KEY"])), 32)
            self.assertNotEqual(subprocess.run(command, capture_output=True).returncode, 0)
            self.assertEqual((secrets / "app_password").read_text().strip(), entries["app_password"])
            result = subprocess.check_output(
                ["docker", "compose", "-f", str(DEPLOY / "compose.yaml"), "--profile",
                 "maintenance", "config", "--format", "json"],
                env={**os.environ, "CONTEXTPLAY_STATE": str(state)}, text=True,
            )
            for value in entries.values():
                self.assertNotIn(value, result)
        profile = json.loads(result)
        services = profile["services"]
        self.assertNotIn("collector", services)
        self.assertNotIn("volumes", services["gateway"])
        self.assertTrue(profile["networks"]["api"]["internal"])
        for name in ("db", "runner", "backup"):
            self.assertEqual(services[name]["network_mode"], "none")
        db = services["db"]
        self.assertIn("listen_addresses=", db["command"])
        self.assertIn("unix_socket_directories=/run/cp-pg,/run/postgresql", db["command"])
        self.assertIn("/run/postgresql:rw,noexec,nosuid,nodev,size=1m,mode=3775,uid=999,gid=999",
                      db["tmpfs"])
        self.assertIn("-h /run/cp-pg", db["healthcheck"]["test"][-1])
        for name in ("api", "runner", "backup"):
            mounts = {mount["target"]: mount for mount in services[name]["volumes"]}
            self.assertEqual(mounts["/run/cp-pg"]["source"], "pg_socket")
            self.assertTrue(mounts["/run/cp-pg"]["read_only"])
            self.assertNotIn("/run/postgresql", mounts)
        for name, service in services.items():
            self.assertTrue(service["read_only"])
            self.assertIn("ALL", service["cap_drop"])
            self.assertGreater(service["pids_limit"], 0)
            if name != "gateway":
                self.assertNotIn("ports", service)
        self.assertEqual(services["gateway"]["ports"][0]["host_ip"], "127.0.0.1")
        api_secrets = {secret["source"] for secret in services["api"]["secrets"]}
        self.assertNotIn("admin_password", api_secrets)
        self.assertNotIn("backup_key", api_secrets)
        backup = services["backup"]
        self.assertEqual(backup["build"]["target"], "backup")
        self.assertEqual({secret["source"] for secret in backup["secrets"]},
                         {"app_password", "backup_key"})
        mounts = {volume["target"]: volume for volume in backup["volumes"]}
        self.assertTrue(mounts["/run/contextplay/team.yaml"]["read_only"])

    def test_split_collector_overlay(self) -> None:
        """The opt-in collector uses the existing private resources and three write-only routes."""
        with TemporaryDirectory() as directory:
            state = Path(directory) / "state"
            subprocess.run([sys.executable, str(DEPLOY / "prepare.py"), str(state)], check=True)
            prepare = [sys.executable, str(DEPLOY / "prepare-collector.py"), str(state)]
            subprocess.run(prepare, check=True)
            self.assertNotEqual(subprocess.run(prepare, capture_output=True).returncode, 0)
            generated = state / "collector-team.yaml"
            self.assertEqual(stat.S_IMODE(generated.stat().st_mode), 0o444)
            policy = yaml.safe_load(generated.read_text())
            self.assertEqual(policy.pop("collector"), {"enabled": True, "split": True})
            policy["tenants"][0]["members"][0]["roles"].remove("collector")
            self.assertEqual(policy, yaml.safe_load((DEPLOY / "team.yaml").read_text()))
            output = subprocess.check_output([
                "docker", "compose", "-f", str(DEPLOY / "compose.yaml"),
                "-f", str(DEPLOY / "compose.collector.yaml"), "--profile", "maintenance",
                "config", "--format", "json",
            ], env={**os.environ, "CONTEXTPLAY_STATE": str(state)}, text=True)
            for secret in (state / "secrets").iterdir():
                self.assertNotIn(secret.read_text().strip(), output)
            services = json.loads(output)["services"]
            # Compose versions differ on whether a false bind option is printed, so it is read from the overlay.
            overlay = yaml.safe_load((DEPLOY / "compose.collector.yaml").read_text())
            self.assertIs(overlay["x-split-policy"]["bind"]["create_host_path"], False)
            for name in ("api", "runner", "collector", "backup"):
                self.assertEqual(overlay["services"][name]["volumes"], [overlay["x-split-policy"]])
                mounts = {mount["target"]: mount for mount in services[name]["volumes"]}
                policy_mount = mounts["/run/contextplay/team.yaml"]
                self.assertEqual(policy_mount["source"], str(generated))
                self.assertTrue(policy_mount["read_only"])
                self.assertIsNot(policy_mount.get("bind", {}).get("create_host_path"), True)
                self.assertEqual(mounts["/var/lib/contextplay"]["source"], "objects")
                self.assertEqual(mounts["/run/cp-pg"]["source"], "pg_socket")

        collector = services["collector"]
        self.assertEqual(collector["command"], ["collect"])
        self.assertEqual(set(collector["networks"]), {"api"})
        self.assertNotIn("ports", collector)
        self.assertTrue(collector["read_only"])
        self.assertIn("ALL", collector["cap_drop"])
        self.assertLessEqual(collector["pids_limit"], services["api"]["pids_limit"])
        self.assertLessEqual(int(collector["mem_limit"]), int(services["api"]["mem_limit"]))
        self.assertLessEqual(float(collector["cpus"]), float(services["api"]["cpus"]))
        self.assertEqual(collector["secrets"], services["api"]["secrets"])
        self.assertEqual(collector["healthcheck"]["test"][-1], "collector")
        gateway = services["gateway"]
        self.assertEqual(set(gateway["depends_on"]), {"api"})
        self.assertEqual(gateway["depends_on"]["api"]["condition"], "service_healthy")
        self.assertTrue(gateway["volumes"][0]["read_only"])
        self.assertEqual(Path(gateway["volumes"][0]["source"]).name, "nginx.collector.conf")
        configuration = (DEPLOY / "nginx.collector.conf").read_text()
        self.assertIn('map "$request_method:$uri" $backend', configuration)
        self.assertIn("default api:8417;", configuration)
        self.assertIn("resolver 127.0.0.11 ", configuration)
        self.assertIn("resolver_timeout 3s;", configuration)
        self.assertIn("proxy_connect_timeout 3s;", configuration)
        self.assertIn("proxy_pass http://$backend;", configuration)
        self.assertIn("proxy_request_buffering off;", configuration)
        routes = re.findall(r"^\s+~(\^\S+\$) collector:8417;$", configuration, re.MULTILINE)
        self.assertEqual(len(routes), 3)
        prefix = "/v1/projects/studio/"
        paths = ["events:batch", "platform/workflows/research/events:batch", "platform/workflows/research/observations"]
        for resource in paths:
            uri = urlsplit(prefix + resource + "?opaque=query").path
            self.assertTrue(any(re.fullmatch(route, "POST:" + uri) for route in routes))
            for method in ("GET", "HEAD", "PUT"):
                self.assertFalse(any(re.fullmatch(route, method + ":" + uri) for route in routes))
        for resource in ["events:batch/other", "operations", "platform/workflows/research/traces"]:
            self.assertFalse(any(re.fullmatch(route, "POST:" + prefix + resource) for route in routes))

    def test_packaged_recovery(self) -> None:
        """Run the recovery CLI from the files copied into the maintenance image."""
        dockerfile = (DEPLOY / "Dockerfile").read_text()
        backup_stage = dockerfile.split("FROM postgres AS backup\n")[1].split("\nFROM ")[0]
        sources = next(line.split()[1:-1] for line in backup_stage.splitlines()
                       if line.startswith("COPY scripts/"))
        allowlist = set((DEPLOY / "Dockerfile.dockerignore").read_text().splitlines())
        with TemporaryDirectory() as directory:
            for source in sources:
                self.assertIn(f"!{source}", allowlist)
                shutil.copyfile(ROOT / source, Path(directory) / Path(source).name)
            command = [sys.executable, "-E", str(Path(directory) / "team-backup.py")]
            for mode in ("snapshot", "checkpoint", "restore"):
                result = subprocess.run([*command, mode, "--help"], cwd=directory,
                                        check=True, capture_output=True, text=True, env={})
                self.assertIn("{snapshot,checkpoint,restore}", result.stdout)
                self.assertIn("--expected-checkpoint-digest", result.stdout)
            invalid = subprocess.run(
                [*command, "restore", "--authority", AUTHORITY,
                 "--backup", "backup", "--objects", "objects", "--checkpoint", "current.json"],
                cwd=directory, capture_output=True, text=True, env={"PGDATABASE": "contextplay"},
            )
            self.assertEqual(invalid.returncode, 2)
            self.assertIn("Restore requires --expected-checkpoint-digest and --team", invalid.stderr)
        subprocess.run(["sh", "-n", str(DEPLOY / "backup.sh")], check=True)

    def recover(self, root: Path, *, free: int, unpack_error: bool = False) -> set[int]:
        """Snapshot and restore one opaque object, returning the inodes flushed by the snapshot."""
        with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
            tool = runpy.run_path(str(ROOT / "scripts/team-backup.py"))
        registry = json.dumps({"projects": [['["sandbox","studio"]', OBJECT]], "tombstones": [], "cursor": 0})
        flushed: set[int] = set()
        real_fsync = os.fsync

        def fsync(descriptor: int) -> None:
            flushed.add(os.fstat(descriptor).st_ino)
            real_fsync(descriptor)

        def query(argv: list[str], **_: Any) -> str:
            return "0\n" if "pg_tables" in argv[-1] else registry

        def run(argv: list[str | Path], **_: Any) -> None:
            if argv[0] == "pg_dump":
                Path(argv[-1]).write_bytes(b"disposable archive")
            elif argv[0] == "pg_restore" and unpack_error:
                raise subprocess.CalledProcessError(1, "pg_restore")

        (root / "objects").mkdir()
        (root / "objects" / OBJECT).write_bytes(b"opaque ciphertext")
        backup_key, deletion_key = os.urandom(32), os.urandom(32)
        with patch("subprocess.check_output", side_effect=query), patch("subprocess.run", side_effect=run):
            with patch("os.fsync", side_effect=fsync):
                tool["snapshot"](root / "backup", root / "objects", backup_key, AUTHORITY)
            digest = tool["checkpoint"](root / "deletion.json", AUTHORITY, deletion_key)
            space = shutil.disk_usage(root)._replace(free=free)
            with patch("shutil.disk_usage", return_value=space):
                tool["restore"](root / "backup", root / "restored", backup_key, AUTHORITY,
                                root / "deletion.json", digest, deletion_key, root / "team.yaml")
        return flushed

    def test_backup_is_durable(self) -> None:
        """A verified backup has flushed its object copies and both directories."""
        with TemporaryDirectory() as directory:
            root = Path(directory)
            flushed = self.recover(root, free=1 << 40)
            for path in (root / "backup" / OBJECT, root / "backup/inventory.json", root / "backup", root):
                self.assertIn(path.stat().st_ino, flushed, path.name)
            self.assertEqual((root / "restored" / OBJECT).read_bytes(), b"opaque ciphertext")

    def test_restore_names_full_staging_space(self) -> None:
        """Every staging step names the full directory and setting, and leaves no partial volume."""
        # The archive has 18 bytes. The appended reconciliation SQL has several thousand.
        for free, unpack_error in ((17, False), (18, True), (18, False)):
            with self.subTest(free=free, unpack_error=unpack_error), TemporaryDirectory() as directory:
                with self.assertRaisesRegex(ValueError, r"temporary space in .*TMPDIR.*deploy/compose\.yaml"):
                    self.recover(Path(directory), free=free, unpack_error=unpack_error)
                self.assertFalse((Path(directory) / "restored").exists())
        with TemporaryDirectory() as directory, self.assertRaises(subprocess.CalledProcessError):
            self.recover(Path(directory), free=1 << 40, unpack_error=True)


if __name__ == "__main__":
    unittest.main()
