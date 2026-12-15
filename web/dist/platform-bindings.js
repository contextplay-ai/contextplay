import {area, badge, button, escape, input, nameOf, select, shortId} from './platform-fields.js';
import {card} from './platform-results.js';
import {icon} from './icons.js';

const emptyDraft = () => ({name:'',new_name:'',activate_at:'',sunset_at:'',reason:''});
const emptyArchive = () => ({name:'',reason:''});
export const bindingResources = ['bindings','binding-renames','binding-archives','binding-decisions'];

export const bindingAuthorityUnavailable = error =>
  [401,403,404,503].includes(error?.status) || error?.code === 'PLACEMENT_UNAVAILABLE';

export function clearBindingInventory(inventory) {
  for (const resource of bindingResources) delete inventory[resource];
}

export function applyBindingRefresh(inventory, results) {
  const denied = results.find(result => result.status === 'rejected' && bindingAuthorityUnavailable(result.reason));
  if (denied) {
    clearBindingInventory(inventory);
    throw denied.reason;
  }
  for (const [index,result] of results.entries()) {
    const resource = bindingResources[index];
    if (result.status === 'fulfilled') inventory[resource] = resource === 'bindings' ? result.value : result.value.items ?? [];
  }
  if (results[0].status === 'rejected') throw results[0].reason;
}

export function bindingSession() {
  return {draft:emptyDraft(),archiveDraft:emptyArchive(),proposal:'',seat:'',busy:false,message:'',error:'',receipt:null};
}

export function bindingProposals(state) {
  return [...(state.inventory['binding-renames'] ?? []),...(state.inventory['binding-archives'] ?? [])]
    .sort((a,b) => (b.created_at ?? 0) - (a.created_at ?? 0) || a.id.localeCompare(b.id));
}

export function bindingChoices(state) {
  return (state.inventory.bindings?.items ?? []).filter(item =>
    item.target === state.agent && item.call === state.call && ['active','deprecated'].includes(item.status));
}

function utc(seconds) {
  if (!Number.isSafeInteger(seconds) || seconds < 0) return '';
  if (seconds > 8.64e12) return `${seconds} Unix seconds (UTC)`;
  return new Date(seconds * 1000).toISOString().replace('T',' ').replace('.000Z',' UTC');
}

function directoryRow(item) {
  const status = item.status === 'reserved' ? 'Reserved' : nameOf(item.status);
  const style = item.status === 'active' ? 'good' : item.status === 'deprecated' ? 'draft' : '';
  const activation = utc(item.activate_at);
  const sunset = utc(item.sunset_at);
  return `<article class="item-row"><div><h3><code>${escape(item.name)}</code></h3>
    <p class="hint">${escape(item.target)}/${escape(item.call)}
      ${activation ? ' · Activation ' + escape(activation) : ''}
      ${sunset ? ' · Sunset ' + escape(sunset) : ''}
      ${item.archived_at != null ? ' · Archived ' + escape(utc(item.archived_at)) : ''}</p>
    </div>${badge(status,style)}</article>`;
}

function responseState(proposal, decisions, directory) {
  const votes = decisions.filter(row => row.proposal === proposal.id);
  if (votes.some(vote => vote.status === 'approved')) return proposal.operation === 'archive' ? 'Archived' : 'Approved';
  if (votes.some(vote => vote.status === 'rejected')) return 'Rejected';
  if (proposal.expected_generation !== directory.generation) return 'Superseded';
  if (Number.isSafeInteger(proposal.expires_at) && proposal.expires_at * 1000 <= Date.now()) return 'Expired';
  return 'Pending review';
}

export function reviewSeats(state, proposal) {
  const permissions = state.inventory.bindings?.permissions;
  const decisions = state.inventory['binding-decisions'];
  if (!state.connection.token || !permissions || permissions.actor === proposal.actor || !decisions) return [];
  const saved = decisions.filter(vote => vote.proposal === proposal.id);
  const first = saved.find(vote => vote.decision === 'approve');
  const seats = [];
  if (permissions.owns?.includes(`${proposal.target}/${proposal.call}`)) seats.push('binding_owner');
  if (permissions.review) seats.push('reviewer');
  return seats.filter(seat => !first || ((first.actor === permissions.actor) === (first.duty === seat)));
}

function reviewForm(state, proposal, status) {
  const ui = state.bindingUI;
  const votes = (state.inventory['binding-decisions'] ?? []).filter(vote => vote.proposal === proposal.id);
  const owner = state.inventory.bindings.permissions?.actor;
  const first = votes.find(vote => vote.decision === 'approve');
  const seats = status === 'Pending review' ? reviewSeats(state,proposal) : [];
  const labels = {binding_owner:'Binding owner',reviewer:'Reviewer'};
  const disabled = ui.busy ? 'disabled' : '';
  const archiving = proposal.operation === 'archive';
  const details = `<div class="field-stack" id="binding-proposal-detail" tabindex="-1"><div><h3>${proposalTitle(proposal)}</h3>
    <p class="hint">${escape(proposal.target)}/${escape(proposal.call)} · Generation ${escape(proposal.expected_generation)}</p></div>
    <p>${escape(proposal.reason)}</p>
    <p class="hint">${archiving ? 'Approval permanently archives this call and all its public names.' :
      `Activation ${escape(utc(proposal.activate_at))} · Sunset ${escape(utc(proposal.sunset_at))}`}<br>
    Review deadline ${escape(utc(proposal.expires_at))}</p>
    <p class="hint">Proposal digest <code>${escape(proposal.proposal_digest)}</code></p>
    ${votes.length ? `<ul class="binding-votes">${votes.map(vote =>
      `<li>${escape(labels[vote.duty] ?? vote.duty)} · ${escape(nameOf(vote.decision))} · ${escape(vote.actor)}</li>`).join('')}</ul>` : ''}`;
  if (!seats.length) return details + '</div>';
  const withdrawal = first?.actor === owner;
  return details + `<form id="binding-review-form" class="field-stack">
    ${select('binding-duty','Review as',seats.map(seat => [seat,labels[seat]]),
      seats.includes(ui.seat) ? ui.seat : seats[0],'',disabled)}
    <p class="hint">${withdrawal ? 'Withdrawing your approval closes this proposal.' :
      archiving ? 'The archive takes effect immediately after both independent approvals. Rejection closes the proposal.' :
      'The schedule takes effect only after both independent approvals. Rejection closes the proposal.'}</p>
    <div class="actions">${withdrawal ? '' : `<button class="btn primary" type="submit" name="decision" value="approve" ${disabled}>Approve</button>`}
      <button class="btn" type="submit" name="decision" value="reject" ${disabled}>${withdrawal ? 'Withdraw approval' : 'Reject'}</button></div>
    </form></div>`;
}

function proposalTitle(proposal) {
  return proposal.operation === 'archive' ? `Archive ${escape(proposal.name)}` :
    `${escape(proposal.name)} → ${escape(proposal.new_name)}`;
}

export function bindingPanel(state) {
  const directory = state.inventory.bindings;
  const ui = state.bindingUI;
  const refresh = button('binding-refresh','Refresh directory','activity','quiet',ui.busy ? 'disabled' : '');
  if (!directory) return `<div id="binding-directory">${card('Binding directory',icon('branch',16),
    `<div class="card-body"><p class="hint">Binding names are unavailable for this workflow.</p>
    ${ui.error ? `<p class="notice error" id="binding-error" role="alert">${escape(ui.error)}</p>` : ''}</div>`,refresh)}</div>`;
  const items = directory.items ?? [];
  const proposals = bindingProposals(state);
  const decisions = state.inventory['binding-decisions'] ?? [];
  const selected = proposals.find(item => item.id === ui.proposal);
  const active = items.filter(item => item.status === 'active' && !item.sunset_at &&
    (!item.proposal || !items.some(old => old.proposal === item.proposal && old.sunset_at && old.status !== 'retired')));
  const canPropose = state.connection.token && directory.permissions?.propose && active.length > 0;
  const canArchive = state.connection.token && directory.permissions?.archive === true && active.length > 0;
  const disabled = ui.busy ? 'disabled' : '';
  const draft = ui.draft;
  const archive = ui.archiveDraft;
  return `<div id="binding-directory">${card('Binding directory',icon('branch',16),`
    <div class="card-body content-stack">
      <p class="hint">Generation <strong id="binding-generation">${escape(directory.generation)}</strong></p>
      ${ui.error ? `<p class="notice error" id="binding-error" role="alert">${escape(ui.error)}</p>` : ''}
      ${ui.message ? `<p role="status">${escape(ui.message)}</p>` : ''}
      <div class="rows" id="binding-names">${items.slice(0,8).map(directoryRow).join('')}
      ${items.length > 8 ? `<details><summary>Show ${items.length - 8} more names</summary>${items.slice(8).map(directoryRow).join('')}</details>` : ''}</div>
      ${canPropose ? `<details id="binding-rename" ${Object.values(draft).some(Boolean) ? 'open' : ''}>
        <summary>Propose a binding rename</summary>
        <form id="binding-rename-form" class="field-stack">
          <div class="control-pair">${select('binding-old-name','Current public name',
            [['','Choose a name'],...active.map(item => [item.name,item.name])],draft.name,'',`required ${disabled}`)}
          ${input('binding-new-name','New public name',draft.new_name,`type="text" maxlength="100" pattern="[A-Za-z0-9_.\\-]+" required ${disabled}`)}</div>
          <div class="control-pair">${input('binding-activation','Activation (UTC)',draft.activate_at,`type="datetime-local" step="1" required ${disabled}`)}
          ${input('binding-sunset','Old name sunset (UTC)',draft.sunset_at,`type="datetime-local" step="1" required ${disabled}`)}</div>
          ${area('binding-reason','Reason',draft.reason,2,'',false,`maxlength="1024" required ${disabled}`)}
          <div class="actions"><button type="submit" class="btn primary" ${disabled}>Submit proposal</button></div>
        </form></details>` : ''}
      ${canArchive ? `<details id="binding-archive" ${Object.values(archive).some(Boolean) ? 'open' : ''}>
        <summary>Propose a binding archive</summary>
        <form id="binding-archive-form" class="field-stack">
          <p class="hint">After both approvals, the call and all its public names are permanently archived. Prior evidence remains available.</p>
          ${select('binding-archive-name','Public name to archive',
            [['','Choose a name'],...active.map(item => [item.name,item.name])],archive.name,'',`required ${disabled}`)}
          ${area('binding-archive-reason','Archive reason',archive.reason,2,'',false,`maxlength="1024" required ${disabled}`)}
          <div class="actions"><button type="submit" class="btn primary" ${disabled}>Submit archive proposal</button></div>
        </form></details>` : ''}
      ${proposals.length ? `<section id="binding-proposals" aria-label="Binding proposals"><h3>Binding proposals</h3><div class="rows">${proposals.map(proposal => {
        const status = responseState(proposal,decisions,directory);
        return `<article class="item-row"><div><h4>${proposalTitle(proposal)}</h4>
          <p class="hint">${escape(status)} · <code>${escape(shortId(proposal.id))}</code></p></div>
          ${button('binding-inspect','Inspect proposal','','quiet',`data-value="${escape(proposal.id)}" ${disabled}`)}</article>`;
      }).join('')}</div></section>` : ''}
      ${selected ? reviewForm(state,selected,responseState(selected,decisions,directory)) : ''}
    </div>`,refresh,'','binding-panel')}</div>`;
}

const draftFields = {
  'binding-old-name':'name','binding-new-name':'new_name','binding-activation':'activate_at',
  'binding-sunset':'sunset_at','binding-reason':'reason'
};

export function rememberBindingField(ui,node) {
  if (Object.hasOwn(draftFields,node.id)) ui.draft[draftFields[node.id]] = node.value;
  if (node.id === 'binding-archive-name') ui.archiveDraft.name = node.value;
  if (node.id === 'binding-archive-reason') ui.archiveDraft.reason = node.value;
  if (node.id === 'binding-duty') ui.seat = node.value;
}

function timestamp(value) {
  if (!/^\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d)?$/.test(value)) return NaN;
  return Date.parse(value + 'Z') / 1000;
}

export function bindingProposal(state) {
  const {draft} = state.bindingUI;
  const generation = state.inventory.bindings.generation;
  const activate_at = timestamp(draft.activate_at);
  const sunset_at = timestamp(draft.sunset_at);
  const new_name = draft.new_name.trim();
  if (!draft.name || !/^[A-Za-z0-9_.-]{1,100}$/.test(new_name) || ['.','..'].includes(new_name) ||
    new_name === draft.name || !draft.reason.trim()) throw new Error('Choose a current name, enter a distinct new name and provide a reason.');
  if (!Number.isSafeInteger(activate_at) || !Number.isSafeInteger(sunset_at) || activate_at <= Math.floor(Date.now()/1000) || sunset_at <= activate_at) {
    throw new Error('Choose a future UTC activation and a later UTC sunset.');
  }
  return {name:draft.name,new_name,reason:draft.reason.trim(),expected_generation:generation,activate_at,sunset_at};
}

export function bindingArchiveProposal(state) {
  const {name,reason} = state.bindingUI.archiveDraft;
  if (!name || !reason.trim()) throw new Error('Choose a current public name and provide an archive reason.');
  return {name,reason:reason.trim(),expected_generation:state.inventory.bindings.generation};
}
