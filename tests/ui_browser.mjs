// Drives the real GUI in headless Chromium. Run by test_ui_browser.py:
//   node ui_browser.mjs URL TOKEN PROFILE_DIR EXAMPLES_JSON
// Prints one JSON object of observations.
import {spawn} from 'node:child_process';
import {readFileSync} from 'node:fs';

const [url, token, profile, examplesFile] = process.argv.slice(2);
const chrome = spawn(process.env.CHROMIUM, ['--headless=new', '--remote-debugging-port=0', '--no-first-run',
  '--user-data-dir=' + profile, 'about:blank'], {stdio: ['ignore', 'ignore', 'pipe']});
try {
  const port = await new Promise((ok, no) => {
    let log = '';
    chrome.stderr.on('data', data => {
      log += data;
      const match = log.match(/DevTools listening on ws:\/\/127\.0\.0\.1:(\d+)/);
      if (match) ok(match[1]);
    });
    chrome.on('exit', () => no(new Error('chromium exited: ' + log)));
  });
  const tabs = await (await fetch(`http://127.0.0.1:${port}/json`)).json();
  const socket = new WebSocket(tabs.find(tab => tab.type === 'page').webSocketDebuggerUrl);
  await new Promise(ok => socket.onopen = ok);
  let id = 0;
  const pending = new Map();
  socket.onmessage = event => { const message = JSON.parse(event.data); pending.get(message.id)?.(message); };
  const send = (method, params) => new Promise(ok => {
    pending.set(++id, ok);
    socket.send(JSON.stringify({id, method, params}));
  });
  const js = async expression => {
    const {result} = await send('Runtime.evaluate', {expression, awaitPromise: true, returnByValue: true});
    if (result.exceptionDetails) throw new Error(result.exceptionDetails.exception.description);
    return result.result.value;
  };
  await send('Page.navigate', {url});
  await js(`new Promise(ok => { const wait = () => typeof updateControls === 'function' && document.readyState === 'complete' ? ok() : setTimeout(wait, 50); wait(); })`);
  await js(`window.confirm = () => true;
    window.settle = async () => { do await new Promise(ok => setTimeout(ok, 50)); while (busy); };
    window.press = async button => { byId(button).click(); await settle(); return byId('status').textContent; };
    window.add = (section, text) => [...document.querySelectorAll('#section-' + section + ' button.add')].find(b => b.textContent === text).click();
    window.type = (path, value) => { const node = document.querySelector('[data-path="' + path + '"]'); node.value = value; node.dispatchEvent(new Event('input')); };
    window.count = selector => document.querySelectorAll(selector).length;
    byId('token').value = ${JSON.stringify(token)}; byId('auth').requestSubmit(); settle()`);
  const seen = {};
  seen.loaded = await js(`[active.revision, draft.interfaces.length, dirty()]`);
  seen.changedByRender = await js(`(() => {
    const changed = [];
    for (const [name, doc] of Object.entries(${readFileSync(examplesFile, 'utf8')})) {
      const expected = JSON.stringify(model.serialize(model.loadDocument(doc)));
      adopt(doc);
      if (dirty() || JSON.stringify(model.serialize(draft)) !== expected) changed.push(name);
    }
    adopt(active.config);
    return changed;
  })()`);
  seen.scalarList = await js(`(() => {
    const rows = () => count('input[data-path^="system.ntp["]');
    add('system', 'Add'); const added = rows();
    type('system.ntp[0]', '192.0.2.9'); const value = draft.system.ntp.join();
    document.querySelector('input[data-path="system.ntp[0]"]').nextElementSibling.click();
    return [added, value, rows(), dirty()];
  })()`);
  seen.objectList = await js(`(() => {
    const rows = () => count('#section-firewall article[data-path]:not([data-path*=".services["])[data-path^="firewall.policies["]');
    const before = rows(); add('firewall', 'Add policy');
    return [rows() - before, byId('commit').disabled];
  })()`);
  seen.emptySections = await js(`(() => {
    adopt(model.emptyDocument());
    add('link_monitor', 'Add monitor');
    add('dhcp', 'Add scope');
    return [count('article[data-path^="link_monitor["]'), count('article[data-path^="dhcp.scopes["]')];
  })()`);
  seen.commit = await js(`(async () => {
    adopt(active.config);
    type('firewall.policies[0].services[0].ports[0]', '8443');
    await press('check'); await press('stage');
    const enabled = !byId('commit').disabled;
    await press('commit');
    return [enabled, active.revision, active.config.firewall.policies[0].services[0].ports];
  })()`);
  console.log(JSON.stringify(seen));
} finally {
  chrome.kill();
}
