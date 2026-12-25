'use strict';

/* Renders one section spec into a card and keeps a path → element index so a
   server problem can scroll to the control that owns it. Paths follow the
   schema's own spelling: interfaces[0].address, routes[1].iface. */

const formModel = window.OegModel;

function el(tag, attrs, children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === undefined || value === false || value === null) continue;
    if (key === 'class') node.className = value;
    else if (key === 'text') node.textContent = value;
    else node.setAttribute(key, value === true ? '' : value);
  }
  for (const child of children || []) if (child) node.append(child);
  return node;
}

function problemPath(text) {
  const split = String(text).indexOf(': ');
  return split === -1 ? '' : String(text).slice(0, split);
}

/* interface names currently in the draft, for the route interface select. */
function refOptions(draft, ref) {
  if (ref === 'zones') {
    const zones = draft.firewall && Array.isArray(draft.firewall.zones) ? draft.firewall.zones : [];
    return zones.map(zone => zone && zone.name).filter(name => typeof name === 'string' && name);
  }
  const rows = Array.isArray(draft[ref]) ? draft[ref] : [];
  return rows.map(row => row && row.name).filter(name => typeof name === 'string' && name);
}

function paintAdvisory(input, field, value) {
  const message = formModel.advisory(field, value);
  const slot = input.closest('.field')?.querySelector('.hint');
  input.classList.toggle('invalid', Boolean(message));
  input.setAttribute('aria-invalid', message ? 'true' : 'false');
  if (slot) slot.textContent = message || field.help || '';
  return message;
}

function bindText(input, field, read, write) {
  input.addEventListener('input', () => {
    let value = input.value;
    if (field.type === 'integer') value = value === '' ? '' : Number(value);
    write(value === '' ? undefined : value);
    paintAdvisory(input, field, value === '' ? undefined : value);
  });
  input.addEventListener('change', () => paintAdvisory(input, field, read()));
}

/* A box reads one object without creating it and writes keys into it. Rendering
   must never change the draft: a group appears on its first value and goes away
   with its last, and writing undefined deletes the key. */
function rowBox(row) {
  return {
    peek: () => row,
    set(key, value) {
      if (value === undefined) delete row[key];
      else row[key] = value;
    },
  };
}

function childBox(parent, name) {
  const peek = () => {
    const value = parent.peek()?.[name];
    return value && typeof value === 'object' && !Array.isArray(value) ? value : undefined;
  };
  return {
    peek,
    set(key, value) {
      let object = peek();
      if (value === undefined) {
        if (!object) return;
        delete object[key];
        if (!Object.keys(object).length) parent.set(name, undefined);
        return;
      }
      if (!object) {
        object = {};
        parent.set(name, object);
      }
      object[key] = value;
    },
  };
}

/* The draft's own array, or a detached one attached when it gains an entry. */
function listOf(box, key) {
  const value = box.peek()?.[key];
  return Array.isArray(value) ? value : [];
}

function makeControl(field, path, read, write, draft, index) {
  let input;
  if (field.type === 'select' || field.type === 'ref') {
    input = el('select', {id: path, 'data-path': path});
    const options = field.type === 'ref' ? refOptions(draft, field.ref) : field.options;
    const current = read();
    if (field.type === 'ref') input.append(el('option', {value: '', text: field.placeholder || 'Select'}));
    for (const option of options) {
      const node = el('option', {value: option, text: option});
      if (option === current) node.selected = true;
      input.append(node);
    }
    if (field.type === 'ref' && current && !options.includes(current)) {
      input.append(el('option', {value: current, text: `${current} (missing)`, selected: ''}));
    }
    input.addEventListener('change', () => {
      write(input.value || undefined);
      paintAdvisory(input, field, input.value);
    });
  } else if (field.type === 'checkbox') {
    input = el('input', {id: path, type: 'checkbox', 'data-path': path});
    input.checked = Boolean(read());
    input.addEventListener('change', () => write(input.checked ? true : undefined));
  } else {
    const type = field.secret ? 'password' : field.type === 'integer' ? 'number' : 'text';
    input = el('input', {
      id: path, type, 'data-path': path, autocomplete: 'off',
      spellcheck: 'false', inputmode: field.type === 'integer' ? 'numeric' : undefined,
    });
    if (field.min !== undefined) input.min = String(field.min);
    if (field.max !== undefined) input.max = String(field.max);
    const value = read();
    input.value = value === undefined || value === null ? '' : String(value);
    bindText(input, field, read, write);
  }
  index.set(path, input);
  const hint = el('p', {class: 'hint', text: field.help || ''});
  return el('div', {class: 'field' + (field.type === 'checkbox' ? ' check' : '')}, [
    el('label', {for: path, text: field.label}),
    input,
    hint,
  ]);
}

function renderListField(card, field, path, values, onChange, index) {
  const rows = el('div', {class: 'scalar-list'});
  const parse = text => field.item === 'integer' && /^\d+$/.test(text) ? Number(text) : text;
  function commit(next) {
    values.splice(0, values.length, ...next);
    onChange(values);
    draw();
  }
  function draw() {
    rows.replaceChildren();
    values.forEach((value, i) => {
      const itemPath = `${path}[${i}]`;
      const input = el('input', {type: field.secret ? 'password' : 'text', 'data-path': itemPath, value: String(value), autocomplete: 'off', spellcheck: 'false'});
      index.set(itemPath, input);
      input.addEventListener('input', () => {
        values[i] = parse(input.value);
        onChange(values);
        paintAdvisory(input, {type: field.item, required: true}, values[i]);
      });
      const remove = el('button', {type: 'button', class: 'icon', text: 'Remove'});
      remove.addEventListener('click', () => commit(values.filter((_, j) => j !== i)));
      rows.append(el('div', {class: 'scalar-row'}, [input, remove]));
    });
    index.set(path, rows);
  }
  draw();
  const add = el('button', {type: 'button', class: 'add', text: field.addLabel || 'Add'});
  add.addEventListener('click', () => commit(values.concat([''])));
  card.append(el('div', {class: 'field'}, [
    el('label', {text: field.label}),
    el('p', {class: 'hint', text: field.help || ''}),
    rows,
    add,
  ]));
}

/* A list of small objects inside a row: DHCP reservations, policy services,
   tunnel subnet pairs. Same row chrome as a top-level list, nested one level,
   so a server path like vpn.tunnels[0].subnets[1].local still has an element. */
function renderObjectList(card, field, path, values, draft, onChange, index) {
  const rows = el('div', {class: 'obj-list nested'});
  function commit(next) {
    values.splice(0, values.length, ...next);
    onChange(true);
  }
  values.forEach((row, i) => {
    if (!row || typeof row !== 'object') return;
    const base = `${path}[${i}]`;
    const body = el('div', {class: 'row-fields'});
    renderFields(body, field.fields, base, rowBox(row), draft, onChange, index);
    const remove = el('button', {type: 'button', class: 'icon', text: 'Remove'});
    remove.addEventListener('click', () => commit(values.filter((_, j) => j !== i)));
    const article = el('article', {class: 'obj-row', 'data-path': base}, [
      el('header', {class: 'row-bar'}, [
        el('strong', {text: row.name || row.proto || `Item ${i + 1}`}),
        remove,
      ]),
      body,
    ]);
    index.set(base, article);
    rows.append(article);
  });
  index.set(path, rows);
  const add = el('button', {type: 'button', class: 'add', text: field.addLabel || 'Add'});
  add.addEventListener('click', () => {
    const blank = {};
    for (const sub of field.fields) if (sub.type === 'select' && sub.options) blank[sub.key] = sub.options[0];
    commit(values.concat([blank]));
  });
  card.append(el('div', {class: 'field'}, [
    el('label', {text: field.label}),
    el('p', {class: 'hint', text: field.help || ''}),
    rows,
    add,
  ]));
}

function renderPair(card, field, path, value, onChange, index) {
  const pair = Array.isArray(value) && value.length === 2 ? value : ['', ''];
  const start = el('input', {type: 'text', 'data-path': `${path}[0]`, value: String(pair[0] ?? ''), autocomplete: 'off', spellcheck: 'false'});
  const end = el('input', {type: 'text', 'data-path': `${path}[1]`, value: String(pair[1] ?? ''), autocomplete: 'off', spellcheck: 'false'});
  index.set(`${path}[0]`, start);
  index.set(`${path}[1]`, end);
  index.set(path, start);
  function write() {
    onChange([start.value, end.value]);
    paintAdvisory(start, {type: 'ip', required: true}, start.value);
    paintAdvisory(end, {type: 'ip', required: true}, end.value);
  }
  start.addEventListener('input', write);
  end.addEventListener('input', write);
  card.append(el('div', {class: 'field'}, [
    el('label', {text: field.label}),
    el('div', {class: 'scalar-row'}, [start, el('span', {text: 'to'}), end]),
    el('p', {class: 'hint', text: field.help || ''}),
  ]));
}

function renderFields(container, fields, base, box, draft, onChange, index) {
  for (const field of fields) {
    const path = base ? `${base}.${field.key}` : field.key;
    const read = () => box.peek()?.[field.key];
    const store = values => box.set(field.key, values.length ? values : undefined);
    if (field.type === 'list') {
      renderListField(container, field, path, listOf(box, field.key), values => {
        store(values);
        onChange();
      }, index);
    } else if (field.type === 'objects') {
      const values = listOf(box, field.key);
      renderObjectList(container, field, path, values, draft, rebuild => {
        if (rebuild) store(values);
        onChange(rebuild);
      }, index);
    } else if (field.type === 'pair') {
      renderPair(container, field, path, read(), value => {
        box.set(field.key, value.some(Boolean) ? value : undefined);
        onChange();
      }, index);
    } else if (field.type === 'group') {
      const group = el('fieldset', {class: 'group'});
      group.append(el('legend', {text: field.label}));
      if (field.help) group.append(el('p', {class: 'hint', text: field.help}));
      renderFields(group, field.fields, path, childBox(box, field.key), draft, onChange, index);
      index.set(path, group);
      container.append(group);
    } else {
      container.append(makeControl(field, path, read, value => {
        box.set(field.key, value);
        onChange();
      }, draft, index));
    }
  }
}

function renderObjectRow(list, spec, row, i, draft, onChange, index) {
  const base = `${spec.id}[${i}]`;
  const body = el('div', {class: 'row-fields'});
  renderFields(body, spec.fields, base, rowBox(row), draft, onChange, index);
  const remove = el('button', {type: 'button', class: 'icon', text: 'Remove'});
  remove.addEventListener('click', () => {
    draft[spec.id].splice(i, 1);
    onChange(true);
  });
  const up = el('button', {type: 'button', class: 'icon', text: 'Up', disabled: i === 0 ? '' : undefined});
  const down = el('button', {type: 'button', class: 'icon', text: 'Down', disabled: i === draft[spec.id].length - 1 ? '' : undefined});
  up.addEventListener('click', () => {
    if (i === 0) return;
    const rows = draft[spec.id];
    [rows[i - 1], rows[i]] = [rows[i], rows[i - 1]];
    onChange(true);
  });
  down.addEventListener('click', () => {
    const rows = draft[spec.id];
    if (i >= rows.length - 1) return;
    [rows[i + 1], rows[i]] = [rows[i], rows[i + 1]];
    onChange(true);
  });
  list.append(el('article', {class: 'obj-row', 'data-path': base}, [
    el('header', {class: 'row-bar'}, [
      el('strong', {text: row.name || row.dst || `Row ${i + 1}`}),
      el('span', {class: 'row-actions'}, [up, down, remove]),
    ]),
    body,
  ]));
  index.set(base, list.lastElementChild);
}

function renderSection(spec, draft, mount, onChange) {
  const index = new Map();
  const card = el('article', {class: 'panel section', id: 'section-' + spec.id, 'data-section': spec.id});
  card.append(el('div', {class: 'panel-heading'}, [
    el('h2', {text: spec.title}),
  ]));
  if (spec.help) card.append(el('p', {class: 'section-help', text: spec.help}));
  const body = el('div', {class: 'section-body'});

  if (!spec.list) {
    renderFields(body, spec.fields, spec.id, childBox(rowBox(draft), spec.id), draft, onChange, index);
  } else {
    const rows = el('div', {class: 'obj-list'});
    (draft[spec.id] || []).forEach((row, i) => renderObjectRow(rows, spec, row, i, draft, rebuild => onChange(rebuild), index));
    body.append(rows);
    const add = el('button', {type: 'button', class: 'add', text: spec.addLabel || 'Add'});
    add.addEventListener('click', () => {
      const blank = {};
      for (const field of spec.fields) if (field.type === 'select' && field.options) blank[field.key] = field.options[0];
      (draft[spec.id] ||= []).push(blank);
      onChange(true);
    });
    body.append(add);
    index.set(spec.id, rows);
  }
  card.append(body);
  const problems = el('ul', {class: 'problems', hidden: ''});
  card.append(problems);
  mount.append(card);
  return {card, index, problems};
}

/* Apply a list of server problem strings. Returns the first element that
   matched, so the caller can move focus. Unmatched problems are left for the
   banner; this never hides one. */
function applyProblems(sections, problems) {
  let first = null;
  const unmatched = [];
  for (const section of sections) {
    section.problems.replaceChildren();
    section.problems.hidden = true;
    for (const node of section.card.querySelectorAll('.invalid')) node.classList.remove('server');
  }
  for (const problem of problems) {
    const path = problemPath(problem);
    let target = null;
    let owner = null;
    if (path) {
      for (const section of sections) {
        if (section.index.has(path)) { target = section.index.get(path); owner = section; break; }
        // A problem on a missing row (interfaces[3].address, or
        // firewall.policies[0].from) lands on the nearest indexed ancestor,
        // which is the row or the list. Longest match wins.
        let best = '';
        for (const key of section.index.keys()) {
          if ((path === key || path.startsWith(key + '.') || path.startsWith(key + '[')) && key.length > best.length) {
            best = key;
          }
        }
        if (best) { target = section.index.get(best); owner = section; break; }
      }
    }
    if (!owner) { unmatched.push(problem); continue; }
    owner.problems.hidden = false;
    owner.problems.append(el('li', {text: problem}));
    const node = target?.classList ? target : target;
    if (node && node.classList) node.classList.add('invalid', 'server');
    if (!first && node && node.focus) first = node;
  }
  return {first, unmatched};
}

window.OegForm = {renderSection, applyProblems, problemPath};
