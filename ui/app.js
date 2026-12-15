'use strict';

const byId = id => document.getElementById(id);
const editor = byId('config');
const views = {overview: 'Overview', configuration: 'Configuration', activity: 'Activity'};
let token = '';
let active = null;
let candidate = null;
let baseline = '';
let busy = false;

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
}

function setEditor(documentValue) {
  baseline = documentValue ? JSON.stringify(documentValue, null, 2) : '';
  editor.value = baseline;
}

function updateControls() {
  const ready = Boolean(token) && !busy;
  const edited = editor.value !== baseline;
  byId('connect').disabled = busy;
  byId('connection').textContent = token ? 'Connected' : 'Disconnected';
  byId('connection-dot').classList.toggle('online', Boolean(token));
  for (const control of document.querySelectorAll('[data-refresh]')) control.disabled = !ready;
  for (const id of ['config', 'file', 'stage', 'target', 'note']) byId(id).disabled = !ready;
  byId('load-active').disabled = !ready || !active?.config;
  byId('commit').disabled = !ready || !candidate;
  byId('rollback').disabled = !ready || !active?.revision;
  byId('editor-state').textContent = !token ? 'Disconnected' : edited ? 'Unsaved edits' : candidate ? 'Staged candidate' : 'Active configuration';
  byId('candidate-state').textContent = !token
    ? 'Connect to check for a staged candidate.'
    : candidate ? 'A validated candidate is ready to commit.' : 'No candidate is staged.';
}

function showData(configResult, candidateResult, journalResult, replaceEditor) {
  active = configResult;
  candidate = candidateResult.candidate;
  if (replaceEditor || editor.value === baseline) setEditor(candidate || active.config);
  const documentValue = active.config;
  const interfaces = documentValue?.interfaces || [];
  const routes = documentValue?.routes || [];
  byId('hostname').textContent = documentValue?.system?.hostname || 'No active configuration.';
  byId('revision').textContent = active.revision ?? 'None';
  byId('interface-count').textContent = interfaces.length;
  byId('route-count').textContent = routes.length;
  rows('interfaces', interfaces.map(port => [
    port.name, port.device, port.role, port.wan && port.address === '0.0.0.0' ? 'DHCP' : `${port.address}/${port.prefix}`,
  ]), 4, 'No interfaces configured.');
  rows('routes', routes.map(route => [route.dst, route.via, route.iface]), 3, 'No routes configured.');
  rows('journal', journalResult.journal.slice().reverse().map(entry => [
    new Date(entry.ts * 1000).toLocaleString(), entry.event, entry.rev, [entry.note, entry.detail].filter(Boolean).join(' · '),
  ]), 4, 'No configuration changes recorded.');
}

async function refresh(credential = token, replaceEditor = false) {
  const data = await Promise.all(['config', 'candidate', 'journal'].map(path => api(path, 'GET', undefined, credential)));
  showData(...data, replaceEditor);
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
    status(error.message, true);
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
    await refresh(credential, editor.value === baseline);
    token = credential;
    byId('token').value = '';
    return 'Connected to the gateway.';
  });
});
for (const button of document.querySelectorAll('[data-refresh]')) {
  button.addEventListener('click', () => run(async () => {
    await refresh();
    return 'Gateway data refreshed.';
  }));
}
editor.addEventListener('input', updateControls);
byId('file').addEventListener('change', async event => {
  const input = event.target;
  const [file] = input.files;
  if (!file) return;
  try { editor.value = await file.text(); }
  catch (error) { status(error.message, true); }
  input.value = '';
  updateControls();
});
byId('load-active').addEventListener('click', () => {
  if (editor.value !== baseline && !confirm('Replace the edits in the editor with the active configuration?')) return;
  editor.value = JSON.stringify(active.config, null, 2);
  updateControls();
});
byId('stage').addEventListener('click', () => run(async () => {
  const result = await api('candidate', 'POST', JSON.parse(editor.value));
  candidate = result.candidate;
  setEditor(candidate);
  return 'Configuration validated and staged.';
}));
byId('commit').addEventListener('click', () => {
  if (editor.value !== baseline && !confirm('Commit the staged candidate? Edits in the editor will stay uncommitted.')) return;
  run(async () => {
    const result = await api('commit', 'POST', {note: byId('note').value});
    byId('note').value = '';
    candidate = null;
    await refresh();
    return `Revision ${result.revision} committed.`;
  });
});
byId('rollback').addEventListener('click', () => {
  const target = byId('target');
  if (!target.reportValidity() || !confirm('Restore the selected configuration revision?')) return;
  run(async () => {
    const result = await api('rollback', 'POST', target.value ? {revision: target.valueAsNumber} : {});
    await refresh();
    return `Revision ${result.revision} restored.`;
  });
});
window.addEventListener('hashchange', showView);
showView();
updateControls();
