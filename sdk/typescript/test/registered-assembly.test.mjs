import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import test from 'node:test';
import {digest, renderResolvedRequest} from '../dist/index.js';

const input = (history = [], overrides = {}, entry = {}, provider = 'offline') => renderResolvedRequest({
  system_prompt:'',user_prompt:'Question',few_shot:[],rag:{query:'',top_k:0,min_score:0,chunks:[]},
  memory:[],tools:[],history,model:{id:'local',temperature:0,top_p:1,seed:0,max_output_tokens:128},
  upstream:{},output_schema:null,context_window:{max_tokens:16384,truncate:'drop',drop_order:['rag','memory','history','few_shot']},
  ...overrides,
},{provider,name:'local:1'},'none',{entry,upstream:{},internal:{},upstream_origins:{}});

const line = (role,content,fields = {}) => ({role,content,name:null,tool_call_id:null,tool_calls:null,...fields});

test('resolved renderer preserves paired turns and dropped content evidence', () => {
  const turns = [line('assistant','Requested tools',{tool_calls:[{id:'a'},{id:'b'}]}),
    line('tool','First reply',{tool_call_id:'b'}),line('tool','Second reply',{tool_call_id:'a'})];
  const whole = input(turns).provenance;
  assert.deepEqual(whole.retained[0].messages,[0,1,2]);
  assert.deepEqual(whole.parts.map(row => row.offset),[0,1,2,0]);
  const trimmed = input(turns,{context_window:{max_tokens:325,truncate:'drop',drop_order:['history']}}).provenance;
  assert.equal(trimmed.dropped[0].rendered_digest,whole.retained[0].rendered_digest);
  assert.deepEqual(trimmed.parts.map(row => row.message),[null,null,null,0]);
  for (const history of [turns.slice(0,2), [...turns,...turns], [turns[0],line('user','Interleaved'),...turns.slice(1)]]) {
    assert.throws(() => input(history),{code:'INVALID_HISTORY'});
  }
});

test('resolved renderer verifies fixture media and pins Unicode 16', () => {
  const binary = Buffer.from('%PDF-1.7\nfixture');
  const media = {type:'fixture_media',media_type:'application/pdf',revision:'fixture-v1',transform:'identity',
    data:binary.toString('base64'),sha256:createHash('sha256').update(binary).digest('hex')};
  const history = [line('user',[media,{'\ue000':'{{ entry.second }}','\u{10000}':'{{ entry.first }}'}])];
  const result = input(history,{rag:{query:'\u1c89 FFI',top_k:1,min_score:2,
    chunks:[{id:'one',document:'doc',version:'v1',text:'\u1c8a ﬃ'}]}},{first:1,second:2});
  assert.equal(result.provenance.retrieval.candidates[0].score,2);
  assert.deepEqual(result.provenance.reads.map(read => read.source),['entry.first','entry.second']);
  assert.deepEqual(result.provenance.parts.filter(row => row.dimension === 'history').map(row => row.transform),['identity','registered-v1']);
  assert.equal(result.provenance.parts.find(row => row.transform === 'identity').digest,digest(media));
  assert.throws(() => input([line('user',[{...media,sha256:'0'.repeat(64)}])]),{code:'INVALID_MEDIA'});
  assert.throws(() => input(history,{}, {first:1,second:2},'ollama'),{code:'PROVIDER_UNSUPPORTED'});
  assert.throws(() => input([line('user','{{ entry.text }}'.repeat(64))],{},{text:'x'.repeat(80000)}),{code:'CONTEXT_LIMIT'});
  assert.throws(() => input([],{system_prompt:null}),{code:'INVALID_INPUT'});
});
