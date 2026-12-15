// Disposable, stopped-cluster restore drills for registered PostgreSQL accounting.
import {equal, ok} from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {randomUUID} from 'node:crypto';
import {cpSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, renameSync, rmSync} from 'node:fs';
import {join} from 'node:path';

export function provision() {
  const root = mkdtempSync('/tmp/cp-recovery-');
  const cluster = join(root,'cluster');
  const socket_dir = join(root,'socket');
  const witness_dir = join(root,'witness');
  const user = 'dispatch_runtime';
  const owner = 'provisioner';
  const dbname = 'postgres';
  const authority_id = randomUUID();
  const port = 5432;
  const command = (binary,...args) => execFileSync(binary,args,{
    encoding:'utf8',timeout:30_000,env:{PATH:process.env.PATH,HOME:root,LC_ALL:'C'},
  });
  let running = false;
  const start = () => {
    command('pg_ctl','-D',cluster,'-l',join(root,'pg.log'),'-o',
      "-c listen_addresses='' -c shared_buffers=16MB -k "+socket_dir+" -p "+port,'-w','start');
    running = true;
  };
  const stop = () => {
    if (running) command('pg_ctl','-D',cluster,'-m','fast','-w','stop');
    running = false;
  };
  const close = () => {
    stop();
    rmSync(root,{recursive:true,force:true});
  };
  const sql = (...args) => command('psql','-XAtw','-h',socket_dir,'-p',String(port),
    '-U',owner,'-d',dbname,'-v','ON_ERROR_STOP=1',...args).trim();
  try {
    for (const path of [socket_dir,witness_dir]) mkdirSync(path,{mode:0o700});
    command('initdb','-D',cluster,'-U',owner,'-E','UTF8','-A','trust','--no-locale');
    start();
    sql('-c','CREATE ROLE dispatch_runtime LOGIN');
    sql('-v','authority_id='+authority_id,'-v','runtime_role='+user,'-f','scripts/dispatch-postgres.sql');
    return {close,metadata:{socket_dir,port,user,dbname,authority_id,witness_dir},
      query: statement => sql('-c',statement),
      withStaleSnapshot(advance,check) {
        const stale = join(root,'inventory-before');
        const current = join(root,'inventory-now');
        stop();
        cpSync(cluster,stale,{recursive:true});
        start();
        advance();
        stop();
        renameSync(cluster,current);
        renameSync(stale,cluster);
        start();
        check();
        stop();
        renameSync(cluster,stale);
        renameSync(current,cluster);
        start();
      },
      async restore({directory,first,run,authority,sends}) {
        const project = join(directory,'.contextplay');
        const snapshot = join(root,'before-project');
        const [filename] = readdirSync(witness_dir);
        ok(filename.endsWith('.sqlite3'));
        const position = join(witness_dir,filename);
        const stalePosition = join(root,'old.sqlite3');
        const stale = join(root,'prior-cluster');
        const current = join(root,'current-cluster');
        // All clients have exited and the application has its approved plans but no runs.
        cpSync(project,snapshot,{recursive:true});
        cpSync(position,stalePosition);
        stop();
        cpSync(cluster,stale,{recursive:true});
        start();
        const one = await run(first,'prompt-key');
        equal(one.status,'completed',JSON.stringify(one.candidate.error));
        equal(sends.length,1);
        const resetProject = () => {
          rmSync(project,{recursive:true,force:true});
          cpSync(snapshot,project,{recursive:true});
        };
        resetProject();
        const duplicate = await run(first,'prompt-key');
        equal(duplicate.candidate.error.code,'DISPATCH_BLOCKED');
        equal(sends.length,1);
        // A lagging local witness catches up when its nonce is still in the remote history.
        cpSync(stalePosition,position);
        equal(authority({op:'status'}).totals.consumed_units,28);
        ok(!readFileSync(position).equals(readFileSync(stalePosition)));
        const generation = sql('-c','SELECT max(generation) FROM contextplay_dispatch.checkpoints');
        ok(Number(generation) > 1);
        // A stale primary retains both the database OID and authority ID. The surviving
        // witness must refuse the old ledger before a request reaches the provider.
        stop();
        renameSync(cluster,current);
        renameSync(stale,cluster);
        start();
        equal(sql('-c','SELECT count(*) FROM contextplay_dispatch.attempts'),'0');
        authority({op:'status'},'STORAGE_ERROR');
        resetProject();
        equal((await run(first,'prompt-key')).candidate.error.code,'POLICY_DENIED');
        equal(sends.length,1);
        stop();
        renameSync(cluster,stale);
        renameSync(current,cluster);
        start();
        equal(authority({op:'status'}).totals.attempts,1);
        const intact = join(root,'retained.sqlite3');
        renameSync(position,intact);
        authority({op:'status'},'STORAGE_ERROR');
        renameSync(intact,position);
        equal(authority({op:'status'}).totals.consumed_units,28);
        equal((await run(first,'different-key')).candidate.error.code,'DISPATCH_BLOCKED');
        equal(sends.length,1);
      },
    };
  } catch (error) {
    close();
    throw error;
  }
}
