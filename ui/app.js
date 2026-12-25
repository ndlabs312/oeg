'use strict';

const byId = id => document.getElementById(id);
const views = {overview: 'Overview', setup: 'Setup', configure: 'Configure', advanced: 'Advanced'};
const model = window.OegModel;
const form = window.OegForm;

let token = '';
let active = null;
let candidate = null;
let draft = model.emptyDocument();
let draftSource = '';
let busy = false;
let checked = false;
let sections = [];

async function api(path, method = 'GET', body, credential = token) {
  const headers = {Authorization: 'Bearer ' + credential};
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  const response = await fetch('/api/v1/' + path, {
    method, headers, cache: 'no-store',
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const result = await response.json();
  if (!response.ok) {
    const error = new Error(response.status === 401 ? 'Check the API token and try again.' : result.error || response.statusText);
    error.status = response.status;
    error.problems = Array.isArray(result.problems) ? result.problems : [];
    throw error;
  }
  return result;
}

function status(message, failed = false) {
  const banner = byId('status');
  banner.hidden = !message;
  banner.classList.toggle('error', failed);
  banner.textContent = message;
}

function showProblems(problems) {
  const mapped = form.applyProblems(sections, problems);
  const lines = problems.length ? problems.join('\n') : '';
  status(lines, problems.length > 0);
  if (mapped.first && mapped.first.focus) mapped.first.focus();
}

function dirty() {
  return JSON.stringify(model.serialize(draft)) !== draftSource;
}

function rows(id, values, columns, empty) {
  const table = byId(id);
  table.replaceChildren();
  if (!values.length) {
    const cell = table.insertRow().insertCell();
    cell.colSpan = columns;
    cell.textContent = empty;
    return;
  }
  for (const valuesRow of values) {
    const row = table.insertRow();
    for (const value of valuesRow) row.insertCell().textContent = value ?? '—';
  }
}

function showView() {
  const hash = location.hash.slice(1);
  const selected = Object.hasOwn(views, hash) ? hash : 'overview';
  for (const view of Object.keys(views)) byId(view).hidden = view !== selected;
  for (const link of document.querySelectorAll('nav a')) {
    if (link.hash === '#' + selected) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  }
  byId('breadcrumb').textContent = views[selected];
  byId('stepper').hidden = selected === 'overview';
  if (selected === 'advanced') syncEditor();
}

function syncEditor() {
  const editor = byId('config');
  if (document.activeElement !== editor) editor.value = JSON.stringify(model.serialize(draft), null, 2);
}

function summary(spec) {
  const value = draft[spec.id];
  if (spec.list) {
    const count = Array.isArray(value) ? value.length : 0;
    return count ? `${count} configured` : 'Not set';
  }
  if (spec.id === 'system') return draft.system?.hostname || 'Not set';
  if (!value || typeof value !== 'object') return 'Not set';
  const present = Object.values(value).filter(item => item !== undefined && item !== null && !(Array.isArray(item) && !item.length) && item !== '').length;
  return present ? 'Configured' : 'Not set';
}

function renderOverview() {
  const committed = active?.config;
  byId('hostname').textContent = committed?.system?.hostname || (token ? 'No active configuration.' : 'Connect to load the committed gateway configuration.');
  byId('revision').textContent = active?.revision ?? 'None';
  byId('interface-count').textContent = (committed?.interfaces || []).length;
  byId('route-count').textContent = (committed?.routes || []).length;
  const cards = byId('overview-cards');
  cards.replaceChildren();
  for (const spec of model.sectionSpecs) {
    const card = document.createElement('a');
    card.href = '#configure';
    card.className = 'jump-card';
    card.dataset.section = spec.id;
    const title = document.createElement('strong');
    title.textContent = spec.title;
    const line = document.createElement('span');
    line.textContent = summary(spec);
    card.append(title, line);
    card.addEventListener('click', () => {
      requestAnimationFrame(() => document.getElementById('section-' + spec.id)?.scrollIntoView({block: 'start'}));
    });
    cards.append(card);
  }
}

function renderSections() {
  const mount = byId('sections');
  const index = byId('section-index');
  mount.replaceChildren();
  index.replaceChildren();
  sections = [];
  for (const spec of model.sectionSpecs) {
    const link = document.createElement('a');
    link.href = '#section-' + spec.id;
    link.textContent = spec.title;
    index.append(link);
    sections.push(form.renderSection(spec, draft, mount, rebuild => {
      checked = false;
      if (rebuild) renderSections();
      updateControls();
      renderOverview();
    }));
  }
}

function adopt(doc) {
  draft = model.loadDocument(doc);
  draftSource = JSON.stringify(model.serialize(draft));
  checked = false;
  renderSections();
  renderOverview();
  syncEditor();
}

function updateControls() {
  const ready = Boolean(token) && !busy;
  const edited = dirty();
  byId('connect').disabled = busy;
  byId('connection').textContent = token ? 'Connected' : 'Disconnected';
  byId('connection-dot').classList.toggle('online', Boolean(token));
  for (const control of document.querySelectorAll('[data-refresh], #setup-apply, .setup-grid input')) control.disabled = !ready;
  for (const id of ['config', 'file', 'note', 'target', 'apply-json']) byId(id).disabled = !ready;
  byId('load-active').disabled = !ready || !active?.config;
  byId('check').disabled = !ready;
  byId('stage').disabled = !ready;
  // Commit only what the editor currently shows. A dirty draft must be staged first.
  byId('commit').disabled = !ready || !candidate || edited;
  byId('rollback').disabled = !ready || !active?.revision;
  byId('editor-state').textContent = !token ? 'Disconnected' : edited ? 'Unsaved draft' : candidate ? 'Matches staged candidate' : 'No staged candidate';
  const step = !token ? '' : edited ? 'draft' : candidate ? 'stage' : active?.revision ? 'commit' : 'draft';
  for (const item of document.querySelectorAll('#stepper li')) item.classList.toggle('here', item.dataset.step === step);
  if (checked && edited === false) document.querySelector('[data-step="check"]').classList.add('here');
}

function showData(configResult, candidateResult, journalResult) {
  active = configResult;
  candidate = candidateResult.candidate;
  rows('journal', (journalResult.journal || []).slice().reverse().map(entry => [
    new Date(entry.ts * 1000).toLocaleString(), entry.event, entry.rev, [entry.note, entry.detail].filter(Boolean).join(' · '),
  ]), 4, 'No configuration changes recorded.');
}

async function refresh(credential = token) {
  const data = await Promise.all(['config', 'candidate', 'journal'].map(path => api(path, 'GET', undefined, credential)));
  showData(...data);
  const source = candidate || active.config;
  if (source && !dirty()) adopt(source);
  else renderOverview();
}

async function run(action) {
  if (busy) return;
  busy = true;
  updateControls();
  status('');
  try {
    status(await action());
  } catch (error) {
    if (error.status === 401) token = '';
    if (error.problems?.length) showProblems(error.problems);
    else status(error.message, true);
  } finally {
    busy = false;
    updateControls();
  }
}

byId('auth').addEventListener('submit', event => {
  event.preventDefault();
  run(async () => {
    const credential = byId('token').value.trim();
    if (!credential) throw new Error('Enter the API token.');
    await refresh(credential);
    token = credential;
    byId('token').value = '';
    if (!active?.config && !candidate) adopt(model.emptyDocument());
    return active?.revision
      ? 'Connected to the gateway.'
      : 'Connected. Bootstrap a runtime revision from the image seed or live console before applying browser changes.';
  });
});

for (const button of document.querySelectorAll('[data-refresh]')) {
  button.addEventListener('click', () => run(async () => {
    if (dirty() && !confirm('Reload from the gateway? Unstaged edits in the draft will be replaced.')) return 'Reload cancelled.';
    draftSource = JSON.stringify(model.serialize(draft));
    await refresh();
    const source = candidate || active.config;
    if (source) adopt(source);
    return 'Gateway data refreshed.';
  }));
}

byId('check').addEventListener('click', () => run(async () => {
  const result = await api('validate', 'POST', model.serialize(draft));
  checked = true;
  showProblems([]);
  const warnings = result.warnings?.length ? ' ' + result.warnings.join(' ') : '';
  return 'Draft checked. Nothing was staged.' + warnings;
}));

byId('stage').addEventListener('click', () => run(async () => {
  const result = await api('candidate', 'POST', model.serialize(draft));
  candidate = result.candidate;
  adopt(candidate);
  return 'Draft validated and staged.';
}));

byId('commit').addEventListener('click', () => {
  if (dirty()) return;
  if (!confirm('Commit the staged candidate?')) return;
  run(async () => {
    const result = await api('commit', 'POST', {note: byId('note').value});
    byId('note').value = '';
    candidate = null;
    await refresh();
    const source = active.config;
    if (source) adopt(source);
    return result.applied
      ? `Revision ${result.revision} committed and applied.`
      : `Revision ${result.revision} committed, but runtime apply is unavailable.`;
  });
});

byId('rollback').addEventListener('click', () => {
  const target = byId('target');
  if (!target.reportValidity() || !confirm('Restore the selected configuration revision?')) return;
  run(async () => {
    const result = await api('rollback', 'POST', target.value ? {revision: target.valueAsNumber} : {});
    await refresh();
    if (active.config) adopt(active.config);
    return result.applied
      ? `Revision ${result.revision} restored and applied.`
      : `Revision ${result.revision} selected, but runtime apply is unavailable.`;
  });
});

byId('setup-apply').addEventListener('click', () => {
  const hostname = byId('setup-hostname').value.trim();
  const wanDevice = byId('setup-wan-device').value.trim();
  const lanDevice = byId('setup-lan-device').value.trim();
  const wanAddress = byId('setup-wan-address').value.trim();
  const lanAddress = byId('setup-lan-address').value.trim();
  const gateway = byId('setup-gateway').value.trim();
  if (!hostname || !wanDevice || !lanDevice || !wanAddress || !lanAddress || !gateway) {
    status('Fill in hostname, both devices, both addresses, and the default gateway.', true);
    return;
  }
  (draft.system ||= {}).hostname = hostname;
  const upsert = (name, device, address, prefix, role) => {
    const existing = draft.interfaces.find(row => row.name === name);
    const next = {name, device, address, prefix: Number(prefix), role};
    if (existing) Object.assign(existing, next);
    else draft.interfaces.push(next);
  };
  upsert('wan1', wanDevice, wanAddress, byId('setup-wan-prefix').value, 'wan');
  upsert('lan1', lanDevice, lanAddress, byId('setup-lan-prefix').value, 'lan');
  const route = {dst: '0.0.0.0/0', via: gateway, iface: 'wan1'};
  const existingRoute = draft.routes.find(row => row.dst === '0.0.0.0/0' && row.iface === 'wan1');
  if (existingRoute) Object.assign(existingRoute, route);
  else draft.routes.push(route);

  const firewall = draft.firewall || (draft.firewall = {});
  const zones = Array.isArray(firewall.zones) ? firewall.zones : (firewall.zones = []);
  const ensureZone = (name, interfaceName) => {
    let zone = zones.find(row => row.name === name);
    if (!zone) {
      zone = {name, interfaces: []};
      zones.push(zone);
    }
    if (!Array.isArray(zone.interfaces)) zone.interfaces = [];
    if (!zone.interfaces.includes(interfaceName)) zone.interfaces.push(interfaceName);
  };
  ensureZone('wan', 'wan1');
  ensureZone('lan', 'lan1');

  const policies = Array.isArray(firewall.policies) ? firewall.policies : (firewall.policies = []);
  const defaultPolicies = [
    {name: 'lan-to-wan-web', services: [{proto: 'tcp', ports: [80, 443]}]},
    {name: 'lan-to-wan-dns', services: [{proto: 'udp', port: 53}]},
    {name: 'lan-to-wan-icmp', services: [{proto: 'icmp'}]},
  ];
  for (const defaults of defaultPolicies) {
    const policy = {from: 'lan', to: 'wan', action: 'accept', ...defaults};
    const existing = policies.find(row => row.name === policy.name);
    if (existing) Object.assign(existing, policy);
    else policies.push(policy);
  }

  const nat = Array.isArray(firewall.nat) ? firewall.nat : (firewall.nat = []);
  const natRule = nat.find(row => row.from === 'lan' && row.to === 'wan');
  if (natRule) natRule.action = 'masquerade';
  else nat.push({from: 'lan', to: 'wan', action: 'masquerade'});

  checked = false;
  renderSections();
  renderOverview();
  updateControls();
  location.hash = '#configure';
  status('Setup written into the draft. Check it, then stage it.');
});

byId('apply-json').addEventListener('click', () => {
  let parsed;
  try { parsed = JSON.parse(byId('config').value); }
  catch (error) { status('That is not valid JSON: ' + error.message, true); return; }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    status('The document must be a JSON object.', true);
    return;
  }
  adopt(parsed);
  status('Draft replaced from the JSON. It is not staged yet.');
  updateControls();
});

byId('load-active').addEventListener('click', () => {
  if (!active?.config) return;
  if (dirty() && !confirm('Replace the draft with the active configuration?')) return;
  adopt(active.config);
  updateControls();
});

byId('file').addEventListener('change', async event => {
  const input = event.target;
  const [file] = input.files;
  if (!file) return;
  try { byId('config').value = await file.text(); }
  catch (error) { status(error.message, true); }
  input.value = '';
});

window.addEventListener('hashchange', showView);
adopt(model.emptyDocument());
showView();
updateControls();
