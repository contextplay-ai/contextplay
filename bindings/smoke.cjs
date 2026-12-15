'use strict';

const assert = require('node:assert/strict');
const { createHash } = require('node:crypto');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { isMainThread, Worker } = require('node:worker_threads');
const cjs = require('contextplay-plan-native');

async function check(fixtures) {
    const esm = await import('contextplay-plan-native');
    assert.equal(esm.decide, cjs.decide);
    assert.equal(esm.render, cjs.render);
    const read = name => JSON.parse(readFileSync(join(fixtures, name)));
    for (const sample of read('planner.json')) {
        const document = Buffer.from(sample.raw ?? JSON.stringify(sample.input));
        assert.deepEqual(JSON.parse(esm.decide(document)), sample.expected, sample.name);
    }
    const { base, cases } = read('renderer.json');
    for (const sample of cases) {
        const document = {
            ...base,
            provider: sample.provider ?? base.provider,
            tool_choice: Object.hasOwn(sample, 'tool_choice') ? sample.tool_choice : base.tool_choice,
            context: { ...base.context, ...sample.context },
        };
        const result = esm.render(Buffer.from(JSON.stringify(document)));
        if (sample.code) {
            assert.deepEqual(JSON.parse(result),
                { code: sample.code, format: 'contextplay-render-v1', ok: false }, sample.name);
        } else {
            assert.equal(createHash('sha256').update(result).digest('hex'), sample.report_sha256, sample.name);
        }
    }
    for (const [operation, format] of [[esm.decide, 'contextplay-plan-v1'], [esm.render, 'contextplay-render-v1']]) {
        for (const input of [Buffer.from([255]), Buffer.from('{"duplicate":1,"duplicate":2}'), Buffer.alloc(262145, 32)]) {
            assert.deepEqual(JSON.parse(operation(input)), { code: 'INVALID_INPUT', format, ok: false });
        }
    }
}

async function main() {
    const fixtures = process.argv[2];
    await check(fixtures);
    if (isMainThread) {
        await new Promise((resolve, reject) => {
            const worker = new Worker(__filename, { argv: [fixtures] });
            worker.once('error', reject);
            worker.once('exit', code => {
                if (code === 0) {
                    resolve();
                } else {
                    reject(new Error(`Native package worker exited with status ${code}`));
                }
            });
        });
    }
}

main().catch(error => {
    console.error(error);
    process.exitCode = 1;
});
