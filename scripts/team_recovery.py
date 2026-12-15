"""Verify independently anchored deletion evidence and reconcile offline team state."""

from __future__ import annotations

import base64
from collections import defaultdict
from contextlib import closing
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import time
from typing import Any
from uuid import UUID, uuid4

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.exceptions import InvalidTag
import yaml
from team_continuity import GOVERNANCE, INTAKE, PLACEMENT
from team_keys import envelope_pin, environment_key, read_envelope

MAX_METADATA_BYTES = 16 * 1024 * 1024
MAX_CHECKPOINT_AGE = 24 * 60 * 60
BACKUP_DOMAIN = b"contextplay.team-backup.v2\0"
DELETION_DOMAIN = b"contextplay.team-deletions.v1\0"
GOVERNED_BACKUP_DOMAIN = b"contextplay.team-backup.v3\0"
GOVERNED_CHECKPOINT_DOMAIN = b"contextplay.team-continuity.v2\0"
PLACEMENT_BACKUP_DOMAIN = b"contextplay.team-backup.v5\0"
PLACEMENT_CHECKPOINT_DOMAIN = b"contextplay.team-continuity.v4\0"
INTAKE_BACKUP_DOMAIN = b"contextplay.team-backup.v4\0"
INTAKE_CHECKPOINT_DOMAIN = b"contextplay.team-continuity.v3\0"
SHA256 = re.compile(r"[0-9a-f]{64}")
WORKFLOW = re.compile(r"[A-Za-z0-9_.-]{1,100}")
KEY = re.compile(r"[A-Za-z0-9+/]{43}=")
YAML_POSITIVE_INTEGER = re.compile(r"^\+?(?:0[x][0-9a-fA-F]+|0o[0-7]+|0b[01]+|0|[1-9][0-9]*)$")
POSTGRES_ENV = frozenset("""
    PATH HOME USER LOGNAME SYSTEMROOT TMPDIR TEMP TMP TZ TZDIR LANG LANGUAGE LC_ALL
    LC_ADDRESS LC_COLLATE LC_CTYPE LC_IDENTIFICATION LC_MEASUREMENT LC_MESSAGES
    LC_MONETARY LC_NAME LC_NUMERIC LC_PAPER LC_TELEPHONE LC_TIME
    KRB5_CONFIG KRB5CCNAME KRB5_CLIENT_KTNAME KRB5_KTNAME
    PGHOST PGHOSTADDR PGPORT PGDATABASE PGUSER PGPASSWORD PGPASSFILE PGCHANNELBINDING
    PGSERVICE PGSERVICEFILE PGSYSCONFDIR PGOPTIONS PGAPPNAME PGCONNECT_TIMEOUT
    PGCLIENTENCODING PGDATESTYLE PGGEQO PGLOCALEDIR PGTZ
    PGTARGETSESSIONATTRS PGLOADBALANCEHOSTS PGREQUIREAUTH
    PGSSLMODE PGREQUIRESSL PGSSLCOMPRESSION PGSSLCERT PGSSLKEY PGSSLCERTMODE
    PGSSLROOTCERT PGSSLCRL PGSSLCRLDIR PGSSLSNI PGSSLNEGOTIATION
    PGSSLMINPROTOCOLVERSION PGSSLMAXPROTOCOLVERSION PGREQUIREPEER
    PGGSSENCMODE PGKRBSRVNAME PGGSSLIB PGGSSDELEGATION
    PGOAUTHISSUER PGOAUTHCLIENTID PGOAUTHCLIENTSECRET PGOAUTHSCOPE
""".split())

PROJECTS = """coalesce((SELECT jsonb_agg(jsonb_build_array(scope,object_id) ORDER BY scope COLLATE "C")
    FROM cp_projects), '[]'::jsonb)"""
TOMBSTONES = """coalesce((SELECT jsonb_agg(jsonb_build_array(scope,workflow,actor,fingerprint,
    floor(extract(epoch FROM created))::bigint) ORDER BY scope COLLATE "C",workflow COLLATE "C")
    FROM cp_platform_tombstones), '[]'::jsonb)"""
CURSOR = "coalesce((SELECT max(id) FROM cp_outbox),0)"
METADATA = f"SELECT jsonb_build_object('projects',{PROJECTS},'tombstones',{TOMBSTONES},'cursor',{CURSOR})"
CONTINUITY = METADATA + f" || jsonb_build_object('governance',{GOVERNANCE},'intake',{INTAKE})"


class TeamSettingsLoader(yaml.BaseLoader):
    """Read team strings without YAML 1.1 implicit booleans or numbers."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[str, Any]:
        """Reject duplicate keys and resolve only the typed key-source fields."""
        result: dict[str, Any] = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in result:
                raise ValueError("Invalid or duplicate team recovery configuration field")
            if key in {"key_env", "envelope"} and value_node.tag == "tag:yaml.org,2002:null":
                value = None
            elif key == "epoch":
                value = self.parse_epoch(value_node)
            else:
                value = self.construct_object(value_node, deep=deep)
            result[key] = value
        return result

    @staticmethod
    def parse_epoch(node: yaml.Node) -> int:
        """Accept YAML integer literals using the same bases as the Rust pin."""
        if (
            not isinstance(node, yaml.ScalarNode)
            or node.tag != "tag:yaml.org,2002:int"
            or not YAML_POSITIVE_INTEGER.fullmatch(node.value)
        ):
            raise ValueError("Invalid team key envelope epoch")
        number = node.value.removeprefix("+")
        base = 0 if number.startswith(("0x", "0o", "0b")) else 10
        return int(number, base)


TeamSettingsLoader.add_implicit_resolver(
    "tag:yaml.org,2002:null", re.compile(r"^(?:null|Null|NULL|~|)$"), ["n", "N", "~", ""],
)
TeamSettingsLoader.add_implicit_resolver(
    "tag:yaml.org,2002:int", YAML_POSITIVE_INTEGER, list("+0123456789"),
)


def canonical(value: Any) -> bytes:
    """Encode the disk contract in stable, compact and ASCII-safe JSON."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def secret(value: str, label: str) -> bytes:
    """Accept only a canonical, padded, 32-byte Base64 key."""
    if not KEY.fullmatch(value):
        raise ValueError(f"Supply a separate random 32-byte Base64 {label}")
    result = base64.b64decode(value, validate=True)
    if base64.b64encode(result).decode("ascii") != value:
        raise ValueError(f"Supply a separate random 32-byte Base64 {label}")
    return result


def checked_uuid(value: str) -> str:
    """Reject path traversal and noncanonical object IDs."""
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError("Expected a canonical UUID")
    return value


def query(sql: str) -> list[str]:
    """Read values through libpq's configured connection."""
    output = subprocess.check_output(
        ["psql", "-XAt", "--set=ON_ERROR_STOP=1", "-c", sql], text=True, timeout=60,
        env=postgres_environment(),
    )
    return output.splitlines()


def postgres_environment() -> dict[str, str]:
    """Pass only supported host and libpq settings to PostgreSQL tools."""
    return {name: value for name, value in os.environ.items() if name in POSTGRES_ENV}


def metadata(*, legacy: bool = False) -> dict[str, Any]:
    """Read pointers, deletions and authority fingerprints in one database snapshot."""
    statement = METADATA if legacy else CONTINUITY
    if not legacy:
        # Older collector databases have neither placement table.
        present = query("SELECT count(*) FROM pg_catalog.pg_tables WHERE schemaname='public' "
                        "AND tablename IN ('cp_placement_anchors','cp_placement_history')")
        if present == ["2"]:
            statement += f" || jsonb_build_object('placement',{PLACEMENT})"
        elif present != ["0"]:
            raise ValueError("Incomplete placement registry")
    state = json.loads(query(statement)[0])
    if not state.get("placement"):
        state.pop("placement", None)
    elif any(row[2] not in ("active", "frozen") for row in state["placement"]):
        raise ValueError("Incomplete placement history")
    if not state.get("intake"):
        state.pop("intake", None)
    if not state.get("governance"):
        state.pop("governance", None)
    return state


def regular_bytes(path: Path, limit: int) -> bytes:
    """Read a bounded metadata document without following links."""
    if path.is_symlink() or not path.is_file():
        raise ValueError("Expected a regular recovery metadata file")
    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Recovery metadata exceeds the byte limit")
    return data


def sign(value: dict[str, Any], key: bytes, domain: bytes) -> bytes:
    """Authenticate the canonical body within its format domain."""
    message = canonical(value)
    return canonical({"body": value, "mac": hmac.digest(key, domain + message, "sha256").hex()})


def protocol(body: dict[str, Any], *, backup: bool) -> tuple[int, bytes]:
    """Use separate authentication domains for each authority inventory."""
    if any(field in body and not body[field] for field in ("governance", "intake", "placement")):
        raise ValueError("Empty authority inventory")
    if "placement" in body:
        return (5, PLACEMENT_BACKUP_DOMAIN) if backup else (4, PLACEMENT_CHECKPOINT_DOMAIN)
    if "intake" in body:
        return (4, INTAKE_BACKUP_DOMAIN) if backup else (3, INTAKE_CHECKPOINT_DOMAIN)
    if "governance" in body:
        return (3, GOVERNED_BACKUP_DOMAIN) if backup else (2, GOVERNED_CHECKPOINT_DOMAIN)
    return (2, BACKUP_DOMAIN) if backup else (1, DELETION_DOMAIN)


def verify(raw: bytes, key: bytes, *, backup: bool) -> dict[str, Any]:
    """Verify canonical encoding and the complete authenticated payload."""
    envelope = json.loads(raw)
    if not isinstance(envelope, dict) or set(envelope) != {"body", "mac"}:
        raise ValueError("Invalid authenticated recovery metadata")
    body, mac = envelope["body"], envelope["mac"]
    if not isinstance(body, dict) or not isinstance(mac, str) or not SHA256.fullmatch(mac):
        raise ValueError("Invalid authenticated recovery metadata")
    version, domain = protocol(body, backup=backup)
    if body.get("format") != version:
        raise ValueError("Unsupported recovery format")
    if not hmac.compare_digest(sign(body, key, domain), raw):
        raise ValueError("Untrusted recovery metadata")
    return body


def scope_parts(scope: str) -> tuple[str, str]:
    """Decode the team service's exact tenant/project AAD scope."""
    decoded = json.loads(scope)
    if (not isinstance(decoded, list) or len(decoded) != 2
            or any(not isinstance(value, str) or not value for value in decoded)
            or json.dumps(decoded, separators=(",", ":"), ensure_ascii=False) != scope):
        raise ValueError("Invalid recovery project scope")
    return decoded[0], decoded[1]


def pointers(records: Any) -> dict[str, str | None]:
    """Validate that scopes and backing files are unique."""
    result: dict[str, str | None] = {}
    objects: set[str] = set()
    if not isinstance(records, list):
        raise ValueError("Invalid recovery project inventory")
    for scope, object_id in records:
        scope_parts(scope)
        if scope in result or object_id in objects:
            raise ValueError("Duplicate recovery project or object")
        if object_id is not None:
            objects.add(checked_uuid(object_id))
        result[scope] = object_id
    return result


def markers(records: Any, scopes: set[str]) -> dict[tuple[str, str], list[Any]]:
    """Bind opaque deletion identities to exact authorized projects."""
    result: dict[tuple[str, str], list[Any]] = {}
    if not isinstance(records, list):
        raise ValueError("Invalid deletion marker inventory")
    for record in records:
        scope, workflow, actor, fingerprint, created = record
        if (scope not in scopes or not isinstance(workflow, str) or not WORKFLOW.fullmatch(workflow)
                or workflow in (".", "..") or not isinstance(actor, str) or not actor
                or not isinstance(fingerprint, str) or not SHA256.fullmatch(fingerprint)
                or type(created) is not int or created < 0 or (scope, workflow) in result):
            raise ValueError("Invalid or duplicate deletion marker")
        result[scope, workflow] = record
    return result


def checkpoint(path: Path, authority: str, key: bytes) -> str:
    """Publish a new immutable independently retained deletion checkpoint."""
    current = metadata()
    body = {"format": 1, "authority": authority, "issued_at": int(time.time()),
            "scopes": sorted(pointers(current["projects"])), "tombstones": current["tombstones"],
            "cursor": current["cursor"]}
    markers(body["tombstones"], set(body["scopes"]))
    for field in ("governance", "intake", "placement"):
        if field in current:
            body[field] = current[field]
    body["format"], domain = protocol(body, backup=False)
    raw = sign(body, key, domain)
    if len(raw) > MAX_METADATA_BYTES:
        raise ValueError("Deletion checkpoint exceeds the byte limit")
    with tempfile.NamedTemporaryFile(dir=path.parent) as file:
        file.write(raw)
        file.flush()
        os.fsync(file.fileno())
        os.link(file.name, path)
        sync_directory(path.parent)
    return hashlib.sha256(raw).hexdigest()


def checkpoint_for_restore(path: Path, expected: str, backup: dict[str, Any], key: bytes) -> dict[str, Any]:
    """Require a fresh independent digest and a monotonic authenticated erasure set."""
    if not SHA256.fullmatch(expected):
        raise ValueError("Expected deletion checkpoint SHA-256 must be lowercase hex")
    raw = regular_bytes(path, MAX_METADATA_BYTES)
    if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), expected):
        raise ValueError("Deletion checkpoint digest mismatch")
    current = verify(raw, key, backup=False)
    if current.get("authority") != backup["authority"]:
        raise ValueError("Deletion checkpoint belongs to another recovery authority or format")
    now = int(time.time())
    issued_at = current["issued_at"]
    if type(issued_at) is not int or not max(now - MAX_CHECKPOINT_AGE, backup["issued_at"]) <= issued_at <= now:
        raise ValueError("Deletion checkpoint is stale or dated in the future")
    scopes = set(current["scopes"])
    if len(scopes) != len(current["scopes"]):
        raise ValueError("Duplicate deletion checkpoint project scope")
    for scope in scopes:
        scope_parts(scope)
    if current.get("placement") != backup.get("placement"):
        raise ValueError("Current placement checkpoint differs from backup")
    if any(row[2] != "frozen" for row in current.get("placement", [])):
        raise ValueError("Restore requires frozen placement records for every enrolled scope")
    if current.get("intake") != backup.get("intake"):
        raise ValueError("Current collector checkpoint differs from backup. Reconcile offline before restore")
    if current.get("governance") != backup.get("governance"):
        raise ValueError("Current governance checkpoint differs from backup. Reconcile offline before restore")
    prior_scopes = set(pointers(backup["projects"]))
    if not prior_scopes <= scopes or type(current["cursor"]) is not int or current["cursor"] < backup["cursor"]:
        raise ValueError("Deletion checkpoint does not cover the backup registry")
    prior = markers(backup["tombstones"], prior_scopes)
    latest = markers(current["tombstones"], scopes)
    if any(latest.get(identity) != previous for identity, previous in prior.items()):
        raise ValueError("Deletion checkpoint rolls back a known tombstone")
    return current


def tenant_keys(path: Path, required: set[str]) -> dict[str, bytes]:
    """Load each affected project's data key from the current operator configuration."""
    if not required:
        return {}
    try:
        settings = yaml.load(path.read_bytes(), Loader=TeamSettingsLoader)
    except yaml.YAMLError:
        raise ValueError("Invalid team recovery configuration") from None
    if not isinstance(settings, dict) or not isinstance(settings.get("tenants"), list):
        raise ValueError("Invalid team recovery configuration")
    tenants: dict[str, dict[str, Any]] = {}
    for item in settings["tenants"]:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str) or item["name"] in tenants:
            raise ValueError("Invalid or duplicate tenant in team recovery configuration")
        tenants[item["name"]] = item

    environment: dict[str, bytes] = {}
    keys: dict[str, bytes] = {}
    for scope in sorted(required):
        tenant, project = scope_parts(scope)
        config = tenants.get(tenant)
        if config is None:
            raise ValueError("Team configuration is missing an affected tenant")
        pin = config.get("envelope")
        name = config.get("key_env")
        if (pin is None) == (name is None):
            raise ValueError("Configure exactly one team data key source")
        if pin is not None:
            envelope, expected, name, identity = envelope_pin(path, pin, tenant, project, settings.get("region"))
        if not isinstance(name, str):
            raise ValueError("Invalid team key environment variable name")
        if name not in environment:
            environment[name] = environment_key(name)
            os.environ.pop(name, None)
        if pin is None:
            keys[scope] = environment[name]
        else:
            _, keys[scope] = read_envelope(envelope, expected, environment[name], identity)
    return keys


def sync_directory(path: Path) -> None:
    """Flush a directory's durable name changes."""
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def write_durable(path: Path, data: bytes) -> None:
    """Publish a new private file without replacing another writer's bytes."""
    with path.open("xb") as file:
        file.write(data)
        file.flush()
        os.fsync(file.fileno())


def reconcile_sqlite(path: Path, project: str, records: list[list[Any]]) -> None:
    """Remove restored descendants and compact the SQLite file before re-encryption."""
    with closing(sqlite3.connect(path)) as db:
        _reconcile(db, project, records)


def _reconcile(db: sqlite3.Connection, project: str, records: list[list[Any]]) -> None:
    """Scrub a single already authenticated SQLite snapshot and reclaim erased pages."""
    db.executescript("""
        PRAGMA journal_mode=DELETE;
        PRAGMA secure_delete=ON;
        PRAGMA temp_store=MEMORY;
        CREATE TABLE IF NOT EXISTS platform_objects (
            project TEXT NOT NULL, workflow TEXT NOT NULL, resource TEXT NOT NULL,
            id TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY(project,workflow,resource,id));
        CREATE TABLE IF NOT EXISTS platform_receipts (
            project TEXT NOT NULL, actor TEXT NOT NULL, key TEXT NOT NULL, fingerprint TEXT NOT NULL,
            response TEXT NOT NULL, workflow TEXT, PRIMARY KEY(project,actor,key));
    """)
    if not db.execute("SELECT 1 FROM pragma_table_info('platform_receipts') WHERE name='workflow'").fetchone():
        db.execute("ALTER TABLE platform_receipts ADD COLUMN workflow TEXT")
    for _, workflow, actor, fingerprint, created in records:
        db.execute("""DELETE FROM platform_objects WHERE project=? AND
            (workflow=? OR (workflow='' AND resource='workflows' AND id=?))""",
                   (project, workflow, workflow))
        db.execute("DELETE FROM platform_receipts WHERE project=? AND workflow=?", (project, workflow))
        existing = db.execute("""SELECT value FROM platform_objects WHERE
            project=? AND workflow='' AND resource='tombstones' AND id=?""", (project, workflow)).fetchone()
        if existing:
            marker = json.loads(existing[0])
            if marker.get("fingerprint") != fingerprint or marker.get("actor") != actor:
                raise ValueError("Encrypted tombstone disagrees with current deletion checkpoint")
        else:
            marker = {"id": workflow, "workflow": workflow, "actor": actor, "status": "erased",
                      "fingerprint": fingerprint, "erased_at": created}
            db.execute("INSERT INTO platform_objects VALUES (?,'','tombstones',?,?)",
                       (project, workflow, canonical(marker).decode("ascii")))
    db.execute("UPDATE platform_receipts SET response='null' WHERE project=? AND workflow IS NULL", (project,))
    db.commit()
    db.execute("VACUUM")


def scrub_snapshot(image: bytes | None, project: str, records: list[list[Any]]) -> bytes:
    """Reconcile in RAM without creating plaintext database or rollback journal files."""
    with closing(sqlite3.connect(":memory:")) as db:
        if not hasattr(db, "deserialize") or not hasattr(db, "serialize"):
            raise ValueError("Recovery requires SQLite serialization support")
        if image is not None:
            if len(image) < 100 or not image.startswith(b"SQLite format 3\0"):
                raise ValueError("Invalid recovery snapshot")
            # Team snapshots are self-contained after checkpoint. SQLite's
            # in-memory deserializer needs rollback-mode header bytes.
            if image[18:20] == b"\x02\x02":
                image = image[:18] + b"\x01\x01" + image[20:]
            db.deserialize(image)
        _reconcile(db, project, records)
        return db.serialize()


def stage_snapshots(
    source: Path, volume: Path, backup: dict[str, Any], current: dict[str, Any], team: Path,
    hashes: dict[str, str],
) -> dict[str, str]:
    """Copy verified unaffected objects and publish scrubbed ciphertext for affected projects."""
    scope_projects = pointers(backup["projects"])
    affected: dict[str, list[list[Any]]] = defaultdict(list)
    for record in current["tombstones"]:
        affected[record[0]].append(record)
    keys = tenant_keys(team, set(affected))
    replacements: dict[str, str] = {}
    for scope, object_id in scope_projects.items():
        if scope not in affected and object_id is not None:
            with (source / object_id).open("rb") as reader, (volume / object_id).open("xb") as writer:
                hasher = hashlib.sha256()
                while chunk := reader.read(1024 * 1024):
                    hasher.update(chunk)
                    writer.write(chunk)
                writer.flush()
                os.fsync(writer.fileno())
            if hasher.hexdigest() != hashes[object_id]:
                raise ValueError("Restored object failed validation")
    for scope, records in affected.items():
        _, project = scope_parts(scope)
        cipher = AESGCM(keys[scope])
        source_id = scope_projects.get(scope)
        plaintext = None
        if source_id is not None:
            ciphertext = (source / source_id).read_bytes()
            if hashlib.sha256(ciphertext).hexdigest() != hashes[source_id]:
                raise ValueError("Affected recovery object changed")
            if len(ciphertext) < 28:
                raise ValueError("Truncated encrypted recovery object")
            try:
                plaintext = cipher.decrypt(ciphertext[:12], ciphertext[12:], f"{scope}:{source_id}".encode())
            except InvalidTag as error:
                raise ValueError("Unable to authenticate affected recovery object") from error
        sanitized = scrub_snapshot(plaintext, project, records)
        del plaintext
        replacement = str(uuid4())
        nonce = os.urandom(12)
        write_durable(volume / replacement, nonce + cipher.encrypt(
            nonce, sanitized, f"{scope}:{replacement}".encode(),
        ))
        replacements[scope] = replacement
    sync_directory(volume)
    sync_directory(volume.parent)
    return replacements


def apply_sql(backup: dict[str, Any], current: dict[str, Any], replacements: dict[str, str]) -> bytes:
    """Run the entire registry restore and tombstone replay in the same SQL transaction."""
    prior = {(row[0], row[1]) for row in backup["tombstones"]}
    restored_pointers = {**pointers(backup["projects"]), **replacements}
    final_projects = [[scope, restored_pointers.get(scope)] for scope in sorted(current["scopes"])]
    payload = {**backup, "current": current, "replacements": replacements, "final_projects": final_projects,
               "new_deletions": [row for row in current["tombstones"] if (row[0], row[1]) not in prior]}
    literal = canonical(payload).decode("ascii").replace("'", "''")
    sql = f"""
    SET standard_conforming_strings=on;
    SET LOCAL search_path=pg_catalog,public;
    CREATE TEMP TABLE recovery_input(doc jsonb);
    INSERT INTO recovery_input VALUES ('{literal}');
    DO $contextplay_recovery$
    DECLARE
        input jsonb := (SELECT doc FROM recovery_input);
        record jsonb;
    BEGIN
        IF {PROJECTS} IS DISTINCT FROM input->'projects'
            OR {TOMBSTONES} IS DISTINCT FROM input->'tombstones'
            OR {CURSOR} IS DISTINCT FROM (input->>'cursor')::bigint
        THEN RAISE EXCEPTION 'Archived registry does not match the authenticated inventory';
        END IF;

        -- Check the actual restored SQL rows, even for a legacy inventory. A backup
        -- made by an older tool cannot silently omit the enrolled authority.
        IF to_regclass('public.cp_governance_scopes') IS NULL THEN
            IF input ? 'governance' THEN RAISE EXCEPTION 'Missing governance registry'; END IF;
        ELSIF {GOVERNANCE} IS DISTINCT FROM coalesce(input->'governance','[]'::jsonb)
        THEN RAISE EXCEPTION 'Restored governance history differs from independent checkpoint';
        END IF;

        IF to_regclass('public.cp_intake_policies') IS NULL THEN
            IF input ? 'intake' THEN RAISE EXCEPTION 'Missing collector policy registry'; END IF;
        ELSIF {INTAKE} IS DISTINCT FROM coalesce(input->'intake','[]'::jsonb)
        THEN RAISE EXCEPTION 'Restored collector history differs from independent checkpoint';
        END IF;

        IF to_regclass('public.cp_placement_anchors') IS NULL
           AND to_regclass('public.cp_placement_history') IS NULL THEN
            IF input ? 'placement' THEN RAISE EXCEPTION 'Missing placement registry'; END IF;
        ELSIF to_regclass('public.cp_placement_anchors') IS NULL
           OR to_regclass('public.cp_placement_history') IS NULL THEN
            RAISE EXCEPTION 'Incomplete placement registry';
        ELSIF {PLACEMENT} IS DISTINCT FROM coalesce(input->'placement','[]'::jsonb)
        THEN RAISE EXCEPTION 'Restored placement history differs from independent checkpoint';
        END IF;

        -- Discard any non-authoritative registration copies, including those
        -- from archives made by older tools. Never restore an erased payload.
        IF to_regclass('public.cp_workflow_reads') IS NOT NULL THEN
            TRUNCATE public.cp_workflow_reads;
        END IF;

        -- Restoring a database must never revive reset or withdrawn reviewer authority.
        -- New observations issue fresh random epochs before any provisional release.
        IF to_regclass('public.cp_review_epochs') IS NOT NULL THEN
            TRUNCATE public.cp_review_epochs;
        END IF;

        -- Pre-envelope backups may duplicate a slide recipe in the SQL
        -- review index. Remove the copy before this transaction can commit.
        UPDATE cp_reviews SET score=score-'bundle' WHERE score ? 'bundle';
        INSERT INTO cp_projects(scope)
            SELECT jsonb_array_elements_text(input->'current'->'scopes') ON CONFLICT DO NOTHING;
        UPDATE cp_projects p SET object_id=new_pointer.value
            FROM jsonb_each_text(input->'replacements') new_pointer WHERE p.scope=new_pointer.key;

        PERFORM setval(
            pg_get_serial_sequence('cp_outbox','id'),
            greatest({CURSOR},(input->'current'->>'cursor')::bigint,1),true
        );
        FOR record IN SELECT jsonb_array_elements(input->'current'->'tombstones') LOOP
            IF to_regclass('public.cp_distribution_signals') IS NOT NULL THEN
                DELETE FROM cp_distribution_signals WHERE scope=(record->>0) AND workflow=(record->>1);
            END IF;
            DELETE FROM cp_jobs WHERE scope=(record->>0) AND
                (platform_workflow=(record->>1) OR platform_workflow IS NULL);
            DELETE FROM cp_requests WHERE scope=(record->>0) AND
                (platform_workflow=(record->>1) OR platform_workflow IS NULL);
            INSERT INTO cp_platform_tombstones(scope,workflow,actor,fingerprint,created)
                VALUES(record->>0,record->>1,record->>2,record->>3,to_timestamp((record->>4)::bigint))
                ON CONFLICT DO NOTHING;
        END LOOP;
        FOR record IN SELECT jsonb_array_elements(input->'new_deletions') LOOP
            INSERT INTO cp_outbox(scope,actor,event,notice)
                VALUES(record->>0,record->>2,'platform/workflows/' || (record->>1) || '/erase',
                    jsonb_build_object('workflow',record->>1,'kind','erase','environment',null,'generation',null));
        END LOOP;
        DELETE FROM cp_snapshot_objects;
        INSERT INTO cp_snapshot_objects(scope,object_id,has_scratch)
            SELECT scope,object_id,false FROM cp_projects WHERE object_id IS NOT NULL;
        IF {PROJECTS} IS DISTINCT FROM input->'final_projects'
            OR {TOMBSTONES} IS DISTINCT FROM input->'current'->'tombstones'
        THEN RAISE EXCEPTION 'Recovery did not apply the current deletion inventory';
        END IF;
    END
    $contextplay_recovery$;
    """
    return sql.encode("utf8")
