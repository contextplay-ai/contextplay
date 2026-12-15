import {icon} from './icons.js';
import {badge, button, details, escape, nameOf, shortId} from './platform-fields.js';
import {card} from './platform-results.js';

function layered(agents) {
  const pending = [...agents];
  const ranks = new Map();
  const layers = [];
  while (pending.length) {
    const index = pending.findIndex(agent => agent.depends_on.every(id => ranks.has(id)));
    if (index === -1) return agents.map(agent => [agent]);
    const [agent] = pending.splice(index, 1);
    const rank = 1 + Math.max(-1,...agent.depends_on.map(id => ranks.get(id)));
    ranks.set(agent.id,rank);
    (layers[rank] ??= []).push(agent);
  }
  return layers;
}

export function observationGraphs(graphs) {
  if (!graphs?.length) return '';
  return `<details class="details observed-graphs"><summary>Integration observations · ${graphs.length} ${graphs.length === 1 ? 'run' : 'runs'}</summary>
    <p class="hint">Captured metadata and correlation only. The observed paths require separate evidence for replay.</p>
    ${graphs.map(graph => `<details class="details"><summary>Observed run ${escape(shortId(graph.run_id))} · ${graph.nodes.length} invocations</summary>
      ${graph.missing_parents?.length ? `<p class="hint">${escape(graph.missing_parents.length)} missing parent invocations</p>` : ''}
      <ul class="observation-list">${graph.nodes.map(node => `<li><code>${escape(node.path.join(' / '))}</code> · ${escape(node.correlation)} · ${node.attempts.length} provider attempts</li>`).join('')}</ul>
      ${details('Observed lineage',graph.edges)}${details('Invocation metadata',graph.nodes)}
    </details>`).join('')}</details>`;
}

export function map(state) {
  const discovery = state.workflow.discovery;
  const agents = discovery.agents;
  const observed = state.run?.candidate?.calls ?? [];
  const edges = discovery.edges ?? [];
  const glyphs = {research:'search', source_review:'book', analysis:'sparkle', writing:'edit', editing:'check'};
  const layers = layered(agents);
  const connections = [
    ...agents.filter(agent => !agent.depends_on.length).map(agent => ['$entry',agent.id]),
    ...edges.map(edge => [edge.from,edge.to]),
    [discovery.output_agent,'$output'],
  ];
  const tile = (name,glyph,label,dependency) =>
    `<span class="node-icon">${icon(glyph,16)}</span><span><strong>${escape(name)}</strong><small>${escape(label)}</small>${dependency ? `<small class="node-dependency">${escape(dependency)}</small>` : ''}</span>`;
  const columns = layers.map(layer => `<div class="graph-column">${layer.map(agent =>
    `<button type="button" class="node" data-graph-node="${escape(agent.id)}" data-action="agent" data-value="${escape(agent.id)}" aria-pressed="${state.agent === agent.id}">
      ${tile(nameOf(agent.id),glyphs[agent.id] ?? 'layers',`${agent.calls.length} ${agent.calls.length === 1 ? 'call' : 'calls'}${observed.some(call => call.agent === agent.id) ? ' · seen' : ''}`,
      'From ' + (agent.depends_on.length ? agent.depends_on.map(nameOf).join(', ') : 'entry input'))}
    </button>`).join('')}</div>`).join('');
  return card('Workflow graph',icon('branch',16),`
    <div class="map">
      <div class="graph-scroll" aria-label="Declared workflow graph" tabindex="0"><div class="node-map" style="--columns:${layers.length + 2}" data-graph-edges="${escape(JSON.stringify(connections))}" data-run="${escape(state.run?.id ?? '')}" data-trace="${escape(JSON.stringify(observed.map(call => call.agent)))}">
        <svg class="graph-lines" aria-hidden="true" focusable="false"></svg>
        <div class="graph-column terminal"><div class="node output" data-graph-node="$entry">${tile('Entry input','inbox','Workflow input')}</div></div>
        ${columns}
        <div class="graph-column terminal"><div class="node output" data-graph-node="$output">${tile('Final output','terminal',nameOf(discovery.output_agent),'From ' + nameOf(discovery.output_agent))}</div></div>
      </div></div>
      <div class="graph-info">
        <details><summary>Declared dependencies · ${edges.length}</summary><ul>${edges.length ? edges.map(edge =>
          `<li>${escape(nameOf(edge.from))} → ${escape(nameOf(edge.to))}${edge.condition ? ' (' + escape(JSON.stringify(edge.condition)) + ')' : ''}</li>`).join('') : '<li>Each agent starts from workflow entry.</li>'}</ul></details>
        ${observed.length ? `<details><summary>Latest run path · ${observed.length} calls</summary><ul>${observed.map(call =>
          `<li>${escape(nameOf(call.agent))} / ${escape(nameOf(call.call))}${call.visit ? ' · visit ' + escape(call.visit) : ''}</li>`).join('')}</ul></details>` : ''}
      </div>
      ${observationGraphs(state.inventory.graphs)}
    </div>`,`<div class="actions">${badge(`${agents.length} agents · ${agents.flatMap(agent => agent.calls).length} call bindings`)}${button('import-observations','Import observations','upload','quiet')}</div>`,'','workflow');
}

let observer;
let animatedRun;
export function attachGraph(root) {
  observer?.disconnect();
  const graph = root.querySelector('[data-graph-edges]');
  if (!graph) return;
  const svg = graph.querySelector('svg');
  const edges = JSON.parse(graph.dataset.graphEdges);
  const nodes = new Map([...graph.querySelectorAll('[data-graph-node]')].map(node => [node.dataset.graphNode,node]));
  function draw() {
    const bounds = graph.getBoundingClientRect();
    if (!bounds.width || !bounds.height) return;
    if (graph.dataset.run && graph.dataset.run !== animatedRun) {
      animatedRun = graph.dataset.run;
      if (!matchMedia('(prefers-reduced-motion: reduce)').matches) {
        for (const [index, agent] of [...new Set(JSON.parse(graph.dataset.trace))].slice(0, 12).entries()) {
          nodes.get(agent)?.animate([{outline:'2px solid #d0baff',outlineOffset:'2px'},
            {outline:'2px solid #d0baff00',outlineOffset:'2px'}],
          {duration:200,delay:index * 110,easing:'ease-out'});
        }
      }
    }
    svg.setAttribute('viewBox',`0 0 ${bounds.width} ${bounds.height}`);
    svg.innerHTML = `<defs><marker id="edge-arrow" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="5" markerHeight="5" orient="auto"><path d="M1 1l6 3-6 3" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"/></marker></defs>` +
      edges.map(([from,to]) => {
        const start = nodes.get(from)?.getBoundingClientRect();
        const finish = nodes.get(to)?.getBoundingClientRect();
        if (!start || !finish) return '';
        const a = start.right - bounds.left + 2;
        const b = start.top - bounds.top + start.height / 2;
        const x = finish.left - bounds.left - 3;
        const y = finish.top - bounds.top + finish.height / 2;
        const middle = (a + x) / 2;
        return `<path d="M${a} ${b} C${middle} ${b},${middle} ${y},${x} ${y}" stroke="currentColor" stroke-width="1.4" fill="none" marker-end="url(#edge-arrow)"/>`;
      }).join('');
  }
  observer = new ResizeObserver(draw);
  observer.observe(graph);
  for (const node of nodes.values()) observer.observe(node);
  draw();
}
