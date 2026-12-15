"""Check governed restore continuity against a disposable PostgreSQL database."""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from team_continuity import GOVERNANCE


FIXTURE = """
INSERT INTO cp_projects(scope,object_id,generation,revision)
VALUES ('z','object-z',1,'revision-z'), ('a','object-a',2,'revision-a'), ('legacy',NULL,NULL,NULL);
INSERT INTO cp_governance_scopes VALUES ('z','demo',1,repeat('a',64)),('a','demo',1,repeat('b',64));
INSERT INTO cp_governance_history(scope,epoch,policy_sha256,changed_at)
VALUES ('a',1,repeat('b',64),'2025-01-01 01:00:00.120000+00');
INSERT INTO cp_requests(scope,actor,request_key,digest,response,platform_workflow)
VALUES ('a','alice','key',decode('aa','hex'),decode('bb','hex'),'research');
INSERT INTO cp_jobs(scope,id,actor,request,state,fence,lease_until,result,created,platform_workflow,
  call_ceiling,batch,study_pages,reused_pages,study_checkpoint_bytes,study_head)
VALUES ('a','job','alice',decode('cc','hex'),'running',1,'2025-01-01 02:00:00.250000+00',
  decode('dd','hex'),'2025-01-01 01:00:00.250000+00','research',1,true,1,0,1,decode('ee','hex'));
INSERT INTO cp_study_pages VALUES ('a','job',0,decode('ff','hex'));
INSERT INTO cp_reviews(scope,evidence,revision,generation,author,reviewer,score,expires)
VALUES ('a','evidence','revision-a',2,'alice','reviewer','{"cases":1}','2025-01-01 02:00:00.250000+00');
INSERT INTO cp_staging VALUES ('a','evidence',2);
INSERT INTO cp_outbox(id,scope,actor,event,generation,revision,notice)
VALUES (10,'a','alice','platform/workflows/research/revoke',2,'revision-a',
        '{"workflow":"research","kind":"revoke","environment":"production","generation":2}'),
       (11,'a','alice','approvals',2,'revision-a',NULL);
INSERT INTO cp_platform_tombstones(scope,workflow,actor,fingerprint)
VALUES ('a','archived','alice',repeat('a',64));
INSERT INTO cp_revision_creators VALUES ('a','revision-a','alice',ARRAY['bob']);
INSERT INTO cp_draft_creators VALUES ('a','draft-a','bob','revision-a');
INSERT INTO cp_federated_members VALUES ('a','alice','demo',decode('01','hex'),decode('02','hex'));
INSERT INTO cp_federated_organizations VALUES ('a','demo',decode('03','hex'));
INSERT INTO cp_team_key_bindings(scope,key_fingerprint) VALUES ('a',decode('04','hex'));
INSERT INTO cp_team_key_history VALUES ('a','older',1,decode('05','hex'));
INSERT INTO cp_team_key_material VALUES
    (decode('06','hex'),'a','data'),(decode('07','hex'),'service','signing');
"""

UPDATES = (
    "UPDATE cp_projects SET object_id='replacement' WHERE scope='a'",
    "UPDATE cp_projects SET generation=3 WHERE scope='a'",
    "UPDATE cp_projects SET revision='replacement' WHERE scope='a'",
    "UPDATE cp_governance_scopes SET archive_policy_sha256=policy_sha256 WHERE scope='a'",
    "UPDATE cp_governance_scopes SET retention_policy_sha256=policy_sha256 WHERE scope='a'",
    "UPDATE cp_governance_scopes SET epoch=2 WHERE scope='a'",
    "UPDATE cp_governance_history SET changed_at=changed_at+interval '1 microsecond' WHERE scope='a'",
    "UPDATE cp_requests SET response=decode('ba','hex') WHERE scope='a'",
    "UPDATE cp_jobs SET fence=2 WHERE scope='a'",
    "UPDATE cp_jobs SET lease_until=lease_until+interval '1 microsecond' WHERE scope='a'",
    "UPDATE cp_jobs SET result=decode('ab','hex') WHERE scope='a'",
    "UPDATE cp_study_pages SET checkpoint=decode('ad','hex') WHERE scope='a'",
    "UPDATE cp_reviews SET score='{\"cases\":2}' WHERE scope='a'",
    "UPDATE cp_staging SET generation=3 WHERE scope='a'",
    "UPDATE cp_platform_tombstones SET actor='bob' WHERE scope='a'",
    "UPDATE cp_revision_creators SET drafters=ARRAY['alice'] WHERE scope='a'",
    "UPDATE cp_draft_creators SET creator='alice' WHERE scope='a'",
    "UPDATE cp_federated_members SET binding=decode('10','hex') WHERE scope='a'",
    "UPDATE cp_federated_organizations SET organization=decode('11','hex') WHERE scope='a'",
    "UPDATE cp_team_key_bindings SET key_fingerprint=decode('12','hex') WHERE scope='a'",
    "UPDATE cp_team_key_history SET epoch=2 WHERE scope='a'",
    "UPDATE cp_team_key_material SET fingerprint=decode('13','hex') WHERE scope='a'",
)


def run(dsn: str, sql: str) -> str:
    """Run synthetic fixture SQL and return query output."""
    return subprocess.check_output(
        ["psql", "-XqAt", "-v", "ON_ERROR_STOP=1", dsn], input=sql, text=True
    ).strip()


def validate(dsn: str) -> None:
    """Check embedding, stable configuration-independent output and tamper detection."""
    run(dsn, (ROOT / "src/team/schema.sql").read_text())
    query = f"SELECT {GOVERNANCE};"
    assert json.loads(run(dsn, query)) == []
    run(dsn, FIXTURE)
    original: list[list[Any]] = json.loads(run(dsn, query))
    assert [scope for scope, _ in original] == ["a", "z"]
    assert all(re.fullmatch(r"[a-f0-9]{64}", digest) for _, digest in original)
    # Pre-enrollment backups have no archive marker column. Opt-out leaves their digest intact.
    legacy = run(dsn, f"BEGIN; ALTER TABLE cp_governance_scopes DROP COLUMN archive_policy_sha256, DROP COLUMN retention_policy_sha256; {query} ROLLBACK;")
    assert json.loads(legacy) == original
    options = "SET TimeZone='Asia/Tokyo'; SET DateStyle='SQL, DMY'; SET bytea_output='escape';"
    assert json.loads(run(dsn, options + query)) == original
    sql = f"""
    DO $test$
    BEGIN
        IF {GOVERNANCE} IS DISTINCT FROM '{json.dumps(original)}'::jsonb THEN
            RAISE EXCEPTION 'Continuity expression disagrees in PL/pgSQL';
        END IF;
    END
    $test$;
    """
    run(dsn, sql)
    for update in UPDATES:
        changed = json.loads(run(dsn, f"BEGIN; {update}; {query} ROLLBACK;"))
        assert changed[0][1] != original[0][1] and changed[1] == original[1], update
    for edit in (
        "UPDATE cp_outbox SET notice=notice || '{\"kind\":\"activate\"}'::jsonb WHERE id=10",
        "DELETE FROM cp_outbox WHERE id=10",
    ):
        cursor, evidence = run(
            dsn, f"BEGIN; {edit}; SELECT max(id) FROM cp_outbox; {query} ROLLBACK;"
        ).splitlines()
        assert cursor == "11"
        changed = json.loads(evidence)
        assert changed[0][1] != original[0][1] and changed[1] == original[1], edit
    irrelevant = "UPDATE cp_projects SET generation=1 WHERE scope='legacy';"
    assert json.loads(run(dsn, irrelevant + query)) == original
    service_key = "UPDATE cp_team_key_material SET fingerprint=decode('14','hex') WHERE scope='service';"
    assert json.loads(run(dsn, service_key + query)) == original

    # Exercise more than one digest chunk and opposite physical insertion orders.
    begin = "BEGIN; SAVEPOINT empty;"
    insert = """
    INSERT INTO cp_requests(scope,actor,request_key,digest,response)
    SELECT 'a','alice','chunk-' || n,decode('a1','hex'),decode('a2','hex')
    FROM generate_series(1,4200) n ORDER BY n
    """
    first = run(dsn, f"{begin} {insert}; {query} ROLLBACK;")
    second = run(dsn, f"{begin} {insert} DESC; {query} ROLLBACK;")
    assert first == second and json.loads(first)[0][1] != original[0][1]


def main() -> None:
    """Start, verify and remove a private throwaway database cluster."""
    with TemporaryDirectory(prefix="cp-team-continuity-", dir="/tmp") as root:
        data = f"{root}/data"
        dsn = f"host={root} user=contextplay dbname=postgres"
        subprocess.run(
            ["initdb", "-D", data, "-U", "contextplay", "-A", "trust"],
            check=True, stdout=subprocess.DEVNULL,
        )
        subprocess.run(
            ["pg_ctl", "-D", data, "-l", f"{root}/pg.log", "-o",
             f"-k {root} -c listen_addresses=''", "-w", "start"],
            check=True, stdout=subprocess.DEVNULL,
        )
        try:
            validate(dsn)
        finally:
            subprocess.run(
                ["pg_ctl", "-D", data, "-m", "fast", "-w", "stop"],
                check=True, stdout=subprocess.DEVNULL,
            )
    print("Governed restore continuity checks passed")


if __name__ == "__main__":
    main()
