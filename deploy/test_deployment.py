"""Exercise pilot configuration and secret generation without a Docker daemon."""

from pathlib import Path
import base64
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from urllib.parse import urlsplit

import yaml

from configure import configure

DEPLOY = Path(__file__).resolve().parent
ROOT = DEPLOY.parent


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
            for name in ("api", "runner", "collector", "backup"):
                mounts = {mount["target"]: mount for mount in services[name]["volumes"]}
                policy_mount = mounts["/run/contextplay/team.yaml"]
                self.assertEqual(policy_mount["source"], str(generated))
                self.assertTrue(policy_mount["read_only"])
                self.assertFalse(policy_mount["bind"]["create_host_path"])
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
                [*command, "restore", "--authority", "6bb5554f-6c5a-4a12-9d96-a22dee64584b",
                 "--backup", "backup", "--objects", "objects", "--checkpoint", "current.json"],
                cwd=directory, capture_output=True, text=True, env={"PGDATABASE": "contextplay"},
            )
            self.assertEqual(invalid.returncode, 2)
            self.assertIn("Restore requires --expected-checkpoint-digest and --team", invalid.stderr)
        subprocess.run(["sh", "-n", str(DEPLOY / "backup.sh")], check=True)


if __name__ == "__main__":
    unittest.main()
