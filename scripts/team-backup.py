"""Back up a stopped team service and restore only with current deletion and governance evidence."""

from __future__ import annotations

import argparse
import hashlib
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

from team_recovery import (
    MAX_METADATA_BYTES, SHA256, apply_sql, checked_uuid, checkpoint,
    checkpoint_for_restore, metadata, pointers, postgres_environment, protocol, query, regular_bytes, secret, sign,
    stage_snapshots, sync_directory, verify, write_durable,
)

LOGGER = logging.getLogger(__name__)


def file_hash(path: Path) -> str:
    """Require a regular file and stream its digest."""
    if path.is_symlink() or not path.is_file():
        raise ValueError("Expected a regular backing file")
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def require_staging(directory: str, needed: int) -> None:
    """Name the full directory and its setting, which a bare ENOSPC or pg_restore status does not."""
    if shutil.disk_usage(directory).free < needed:
        raise ValueError(
            f"Not enough temporary space in {tempfile.gettempdir()} to stage the registry archive and its SQL. "
            "Set TMPDIR to a larger private directory. In the Compose pilot, raise the size of the backup "
            "service's /tmp tmpfs in deploy/compose.yaml, and its mem_limit if needed"
        )


def snapshot(backup: Path, volume: Path, key: bytes, authority: str) -> None:
    """Copy only objects still referenced by the stopped installation."""
    original = metadata()
    backup.mkdir(mode=0o700)
    dump = backup / "registry.dump"
    # Rebuild disposable registry copies only from the restored canonical state.
    subprocess.run(["pg_dump", "--format=custom", "--no-owner", "--no-acl",
                    "--exclude-table-data=public.cp_workflow_reads", "--file", dump],
                   check=True, env=postgres_environment())
    files = {"registry.dump": file_hash(dump)}
    for name in sorted(object_id for object_id in pointers(original["projects"]).values() if object_id):
        source = volume / name
        files[name] = file_hash(source)
        shutil.copyfile(source, backup / name)
        if file_hash(backup / name) != files[name]:
            raise ValueError("Changed object during backup")
        with (backup / name).open("rb") as copy:
            os.fsync(copy.fileno())
    if original != metadata():
        raise ValueError("Stop writers before creating a backup")
    version, domain = protocol(original, backup=True)
    inventory = sign({"format": version, "authority": authority, "issued_at": int(time.time()),
                      "files": files, **original}, key, domain)
    if len(inventory) > MAX_METADATA_BYTES:
        raise ValueError("Backup inventory exceeds the byte limit")
    write_durable(backup / "inventory.json", inventory)
    sync_directory(backup)
    sync_directory(backup.parent)
    LOGGER.info("Verified %d active encrypted objects", len(files) - 1)


def restore(
    backup: Path, volume: Path, key: bytes, authority: str, checkpoint_path: Path,
    expected: str, deletion_key: bytes, team: Path,
) -> None:
    """Authenticate all inputs, then restore a scrubbed registry in one transaction."""
    if checkpoint_path.resolve().is_relative_to(backup.resolve()):
        raise ValueError("Hold the current deletion checkpoint independently of the backup")
    manifest = regular_bytes(backup / "inventory.json", MAX_METADATA_BYTES)
    inventory = verify(manifest, key, backup=True)
    if inventory.get("authority") != authority:
        raise ValueError("Unsupported backup format or recovery authority")
    current = checkpoint_for_restore(checkpoint_path, expected, inventory, deletion_key)
    old_pointers = pointers(inventory["projects"])
    files = inventory["files"]
    documented = {key for key in old_pointers.values() if key} | {"registry.dump"}
    if not isinstance(files, dict) or set(files) != documented:
        raise ValueError("Backup files do not match the authenticated project inventory")
    for name, expected_hash in files.items():
        if not isinstance(expected_hash, str) or not SHA256.fullmatch(expected_hash) or file_hash(backup / name) != expected_hash:
            raise ValueError("Recovery file digest mismatch")
    if query("SELECT count(*) FROM pg_tables WHERE schemaname NOT IN ('pg_catalog','information_schema')") != ["0"]:
        raise ValueError("Recovery requires a fresh, empty database")

    # Nothing is published in PostgreSQL while affected snapshots are decrypted and scrubbed.
    with tempfile.TemporaryDirectory() as staging, tempfile.TemporaryFile() as unpack:
        archive = Path(staging) / "registry.dump"
        require_staging(staging, (backup / "registry.dump").stat().st_size)
        shutil.copyfile(backup / "registry.dump", archive)
        if file_hash(archive) != files["registry.dump"]:
            raise ValueError("Recovery archive changed after verification")
        try:
            subprocess.run(["pg_restore", "--file=-", "--no-owner", "--no-acl", archive],
                           stdout=unpack, check=True, env=postgres_environment())
        except subprocess.CalledProcessError:
            require_staging(staging, 64 * 1024)
            raise
        volume.mkdir(mode=0o700)
        try:
            replacements = stage_snapshots(backup, volume, inventory, current, team, files)
            reconciliation = apply_sql(inventory, current, replacements)
            require_staging(staging, len(reconciliation))
            unpack.seek(0, os.SEEK_END)
            unpack.write(reconciliation)
            unpack.seek(0)
        except Exception:
            # No database writes can have been sent yet. Never discard files after an uncertain commit.
            shutil.rmtree(volume)
            raise
        subprocess.run(["psql", "-Xq", "--single-transaction", "--set=ON_ERROR_STOP=1", "-f", "-"],
                       stdin=unpack, check=True, env=postgres_environment())
    expected_pointers = {**old_pointers, **replacements}
    actual_pointers = pointers(metadata(legacy=True)["projects"])
    if actual_pointers != {scope: expected_pointers.get(scope) for scope in current["scopes"]}:
        raise ValueError("Restored project pointers do not match the reconciled inventory")
    LOGGER.info("Recovered %d encrypted objects and applied %d current tombstones",
                sum(object_id is not None for object_id in actual_pointers.values()), len(current["tombstones"]))


def main() -> None:
    """Require explicit backup, destination and deletion authority configuration."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["snapshot", "checkpoint", "restore"])
    parser.add_argument("--authority", required=True, help="Stable installation UUID")
    parser.add_argument("--backup", type=Path)
    parser.add_argument("--objects", type=Path)
    parser.add_argument("--checkpoint", type=Path)
    parser.add_argument("--expected-checkpoint-digest")
    parser.add_argument("--team", type=Path, help="Current team configuration used to locate data key sources")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    os.umask(0o077)
    if not os.environ.get("PGDATABASE"):
        parser.error("Set PGDATABASE explicitly")
    if args.mode in ("snapshot", "restore") and (not args.backup or not args.objects):
        parser.error("Snapshot and restore require --backup and --objects")
    if args.mode in ("checkpoint", "restore") and not args.checkpoint:
        parser.error("Checkpoint and restore require --checkpoint")
    if args.mode == "restore" and (not args.expected_checkpoint_digest or not args.team):
        parser.error("Restore requires --expected-checkpoint-digest and --team")
    try:
        authority = checked_uuid(args.authority)
        backup_value = os.environ.pop("CONTEXTPLAY_BACKUP_KEY", "")
        deletion_value = os.environ.pop("CONTEXTPLAY_DELETION_KEY", "")
        if args.mode == "checkpoint":
            digest = checkpoint(args.checkpoint, authority, secret(deletion_value, "CONTEXTPLAY_DELETION_KEY"))
            sys.stdout.write(f"{digest}\n")
        else:
            key = secret(backup_value, "CONTEXTPLAY_BACKUP_KEY")
            if args.mode == "snapshot":
                snapshot(args.backup, args.objects, key, authority)
            else:
                deletion_key = secret(deletion_value, "CONTEXTPLAY_DELETION_KEY")
                if deletion_key == key:
                    raise ValueError("Use distinct backup and deletion checkpoint keys")
                restore(args.backup, args.objects, key, authority, args.checkpoint,
                        args.expected_checkpoint_digest, deletion_key, args.team)
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Recovery refused: {error}\n")


if __name__ == "__main__":
    main()
