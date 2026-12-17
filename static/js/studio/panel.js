/* The inspector, right panel of the studio: the lab summary
   when nothing is selected, the node (General, Network with the faceplate, Access, Volumes for
   apps), the link (its two interfaces, label, MTU), and the validation issues of the server
   on the element and the field they concern.

   JavaScript rather than HTMX: the inspector edits the in-memory topology, which the
   server has not seen until the save, and must answer each edit without a round trip. Built
   with DOM calls and textContent, never from HTML strings, because names, labels and messages
   come from users. */

import '../ns-utils.js';
import {
  StudioError, fileContent, fileSize, formatAdvanced, formatEnv, formatExec, formatWaitFor,
} from './model.js';

const GROUPS = [
  ['router', 'router', 'routers', 'swap'],
  ['firewall', 'firewall', 'firewalls', 'shield'],
  ['app', 'app', 'apps', 'server'],
];

/* Inspector tab of each field of a node issue (the issue `field`); `head` is the name. */
const FIELD_TAB = {
  name: 'head',
  template: 'general',
  image_reference: 'general',
  startup_version: 'general',
  cpu: 'general',
  memory_mb: 'general',
  label: 'general',
  env: 'general',
  exec: 'general',
  // The Advanced section and the files of the node.
  type: 'general',
  credentials: 'general',
  license: 'general',
  entrypoint: 'general',
  cmd: 'general',
  startup_delay: 'general',
  stages: 'general',
  enforce_startup_config: 'general',
  suppress_startup_config: 'general',
  advanced: 'general',
  files: 'general',
  mgmt_on: 'network',
  mgmt_mode: 'network',
  mgmt_ipv4: 'network',
  forwards: 'access',
  volumes: 'volumes',
};

/* The inspector tab of an issue field: `volumes.<volume id>` (one volume) is on the Volumes
   tab; null for a field no tab shows. */
function fieldTab(field) {
  const base = String(field || '').split('.')[0];
  return Object.prototype.hasOwnProperty.call(FIELD_TAB, base) ? FIELD_TAB[base] : null;
}

const LINK_FIELDS = ['a_interface', 'b_interface', 'label', 'mtu'];

/* Issue fields an edit makes stale, when they are not the edited field itself. */
const EDIT_ISSUES = {
  startup: ['startup_version'],
  mgmt_mode: ['mgmt_mode', 'mgmt_ipv4'],
  mgmt_on: ['mgmt_on', 'mgmt_ipv4'],
};

export function icon(name) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('class', 'ic');
  svg.setAttribute('aria-hidden', 'true');
  const use = document.createElementNS('http://www.w3.org/2000/svg', 'use');
  use.setAttribute('href', `#i-${name}`);
  svg.appendChild(use);
  return svg;
}

/* A DOM element and a size in bytes: the shared helpers of static/js/ns-utils.js. */
const { el } = globalThis.NS;
export const { formatBytes } = globalThis.NS;

function plural(n, one, many) {
  return `${n} ${n === 1 ? one : many || `${one}s`}`;
}

function categoryIcon(category) {
  const group = GROUPS.find((g) => g[0] === category);
  return group ? group[3] : 'box';
}

/* Memory is stored in MB and typed in GB. */
function gb(mb) {
  return String(Math.round((Number(mb) / 1024) * 100) / 100);
}

/* A field typed in, whose change event comes when the focus leaves it. */
function typed(target) {
  return target.matches('textarea, input:not([type=checkbox])');
}

/* How many entries a field typed as lines holds (environment, exec): the lines typed, not
   blank, or the entries of the stored value. A count shown, nothing checked. */
function entries(value) {
  if (typeof value === 'string') return value.split('\n').filter((line) => line.trim()).length;
  return Array.isArray(value) ? value.length : Object.keys(value || {}).length;
}

function pairs(list, kind) {
  return list.map((issue) => [kind, issue]);
}

export class Panel {
  /* hooks: `edited(change)` after each edit of the model (change: {node, link, lab, field}),
     `select(nodes, links)`, `askDelete()`, `confirm({title, text, action, ok})`,
     `toast(message, status)`. */
  constructor(root, model, config, hooks) {
    this.root = root;
    this.model = model;
    this.config = config;
    this.hooks = hooks;
    this.pulls = new Map(); // reference -> what its Pull button says while it is pulled
    this.tab = 'general';
    /* Collapsible sections the user opened (Advanced, Files...), kept across redraws. */
    this.openSections = new Set();
    this.selection = { nodes: new Set(), links: new Set(), stacks: new Set() };
    this.issues = { errors: [], warnings: [] };
    /* What the server says next to its validation (`summary`): issue counts, start
       verdict, nodes per category, memory estimate, pending forwards. Null until it answers. */
    this.overview = null;
    this.bind();
  }

  get locked() {
    return !!this.config.locked;
  }

  /* A deployed lab with write access: only the port forwards change. */
  get forwardsOnly() {
    return this.locked && !!this.config.forwards_editable;
  }

  /* ---------- issues ---------- */

  setIssues(issues) {
    this.issues = { errors: issues.errors || [], warnings: issues.warnings || [] };
    this.overview = issues.summary || null;
  }

  /* An edited field: its server issues were about the old value, they go until the server
     validates the new one (a moment later), so the message never contradicts the field. */
  dropIssues({ node, link, field }) {
    const item = node ? this.model.node(node) : link ? this.model.link(link) : null;
    if (!item || !field) return;
    const fields = new Set(EDIT_ISSUES[field] || [field]);
    const t = `${node ? 'node' : 'link'}:${item.id}`;
    const keep = (i) => !(i.target === t && fields.has(i.field));
    this.issues = { errors: this.issues.errors.filter(keep), warnings: this.issues.warnings.filter(keep) };
  }

  /* Issues of one element as [kind, issue] pairs, errors first; target `node:<payload id>`. */
  issuesOf(kind, element) {
    const t = `${kind}:${element.id}`;
    return [
      ...pairs(this.issues.errors.filter((i) => i.target === t), 'error'),
      ...pairs(this.issues.warnings.filter((i) => i.target === t), 'warning'),
    ];
  }

  /* The messages of a field under it, and `is-invalid` on the field for an error. */
  feedback(own, field, input) {
    const list = own.filter(([, i]) => i.field === field);
    if (input && list.some(([k]) => k === 'error')) input.classList.add('is-invalid');
    if (!list.length) return null;
    const missing = field === 'image_reference' && this.config.can_pull && this.hooks.pullImage && input
      && list.some(([kind, issue]) => kind === 'error' && issue.code === 'image_missing');
    // A node whose template has no image yet: the server gives administrators the Images page.
    const images = this.config.urls && this.config.urls.images;
    const none = field === 'image_reference' && images && list.some(([, issue]) => issue.code === 'image_none');
    return el('div', { class: 'st-feedback', 'data-issues': field },
      [...list.map(([kind, issue]) => el('div', { class: `st-feedback-${kind}`, text: issue.message })),
        missing ? this.pullButton(input.value) : null,
        none ? el('a', { class: 'st-feedback-link', href: images, target: '_blank', rel: 'noopener', text: 'Open the Images page' }) : null]);
  }

  /* The Pull button under a missing image; while the registries are asked it says so (`pulls`,
     kept here so that a redraw does not lose it); once a pull runs, the box of the server that
     follows it stands in its place (watchPull). */
  pullButton(reference) {
    const box = this.pullBox(reference);
    if (box) return box;
    const state = this.pulls.get(reference);
    return el('button', { type: 'button', class: 'btn btn-sm btn-outline-secondary st-pull',
      'data-pull-image': reference, disabled: !!state, text: state || 'Pull it from the registries' });
  }

  /* The box that follows the pull of `reference`, kept in the page (#st-pull-park). */
  pullBox(reference) {
    const park = typeof document === 'undefined' ? null : document.getElementById('st-pull-park');
    return park ? park.querySelector(`[data-pull-watch="${CSS.escape(reference)}"]`) : null;
  }

  /* Follow the pull of `reference` that just started: a box that htmx fills every 2 s with
     where it stands, from the server (PullStatusView, image/partials/pull_status.html), parked
     in the page like the Packs groups and shown in place of the Pull button. Its last answer
     stops the polling, says how it ended (a toast) and sends `pull-ended`: the box goes, the
     editor validates again after a pull that worked. */
  watchPull(reference, url) {
    const park = typeof document === 'undefined' ? null : document.getElementById('st-pull-park');
    this.pulls.delete(reference);
    if (!park || !window.htmx) return;
    const box = el('div', { class: 'st-pull-watch', 'data-pull-watch': reference, 'hx-get': url,
      'hx-trigger': 'load, every 2s', 'hx-swap': 'innerHTML' });
    // After the other events of the answer (the toast), which bubble from the box.
    box.addEventListener('pull-ended', (e) => setTimeout(() => {
      box.remove();
      if (e.detail && e.detail.ok && this.hooks.pullReady) this.hooks.pullReady();
      else this.render(this.selection);
    }, 0));
    park.append(box);
    window.htmx.process(box);
    // The button shown takes the box's place and stays in it (disabled) until the first answer.
    const button = [...this.root.querySelectorAll('[data-pull-image]')].find((b) => b.dataset.pullImage === reference);
    if (button) {
      button.replaceWith(box);
      box.append(button);
    }
  }

  /* Put the pull boxes shown back in the page before the inspector is drawn again. */
  parkPulls() {
    const park = typeof document === 'undefined' ? null : document.getElementById('st-pull-park');
    if (park) park.append(...this.root.querySelectorAll('[data-pull-watch]'));
  }

  /* Say on the Pull buttons of `reference` that the registries are asked; null puts them back. */
  setPull(reference, text) {
    if (text) this.pulls.set(reference, text);
    else this.pulls.delete(reference);
    document.querySelectorAll('[data-pull-image]').forEach((button) => {
      if (button.dataset.pullImage !== reference) return;
      button.disabled = !!text;
      button.textContent = text || 'Pull it from the registries';
    });
  }

  /* Callouts for issues that concern the element but none of the fields shown. */
  callouts(list) {
    if (!list.length) return null;
    return el('div', { class: 'st-issues' }, list.map(([kind, issue]) => el('div',
      { class: `callout callout--${kind === 'error' ? 'danger' : 'warning'}`, 'data-issue-kind': kind },
      icon(kind === 'error' ? 'alert' : 'info'), el('div', {}, el('p', { text: issue.message })))));
  }

  /* ---------- rendering ---------- */

  /* Draw the inspector of `selection`. `keepTyped` (a redraw for a validation answer, not for
     an edit): what is typed in an add row (volume, port forward, file) and not added yet stays,
     the answer must not wipe it while the user types. */
  render(selection = this.selection, { keepTyped = false } = {}) {
    const node = this.current('nodes');
    const typedRows = keepTyped ? [...this.root.querySelectorAll('.st-vol-add [id], .st-fw-add [id]')]
      .filter((input) => input.matches('input:not([type=file]):not([type=checkbox]), select, textarea'))
      .map((input) => [input.id, input.value]) : [];
    this.selection = selection;
    const nodes = [...selection.nodes].map((uid) => this.model.node(uid)).filter(Boolean);
    const links = [...selection.links].map((uid) => this.model.link(uid)).filter(Boolean);
    const stacks = [...(selection.stacks || [])].map((uid) => this.model.instance(uid)).filter(Boolean);
    this.parkPacks();
    this.parkPulls();
    let content;
    if (stacks.length === 1 && !nodes.length && !links.length) content = this.stack(stacks[0]);
    else if (nodes.length + links.length > 1) content = this.several(nodes, links);
    else if (nodes.length === 1) content = this.node(nodes[0]);
    else if (links.length === 1) content = this.link(links[0]);
    else content = this.summary();
    const focus = this.focusKey();
    this.root.replaceChildren(...content.filter(Boolean));
    if (typedRows.length && this.current('nodes') === node) {
      for (const [id, value] of typedRows) {
        const input = this.root.querySelector(`#${CSS.escape(id)}`);
        if (input && !input.disabled) input.value = value;
      }
    }
    this.restoreFocus(focus);
  }

  /* Rendering replaces the fields: the focus goes back to the field with the same key. */
  focusKey() {
    const active = document.activeElement;
    if (!active || !this.root.contains(active)) return null;
    for (const key of ['data-f', 'data-lf', 'data-lab', 'data-itab', 'data-mgmode', 'data-st-delete', 'id']) {
      if (active.hasAttribute(key)) return `[${key}="${CSS.escape(active.getAttribute(key))}"]`;
    }
    return null;
  }

  restoreFocus(selector) {
    if (!selector) return;
    const target = this.root.querySelector(selector);
    if (target && !target.disabled) target.focus();
  }

  head(iconName, tone, title, sub, action, badge) {
    const tile = el('span', { class: `st-ins-tile st-ins-tile--${tone}` }, icon(iconName));
    const id = el('div', { class: 'st-ins-id' }, el('div', { class: 'st-ins-title' }, title),
      el('div', { class: 'st-ins-sub' }, sub));
    return el('header', { class: 'st-ins-head' }, tile, id, badge, action);
  }

  deleteButton(label) {
    return el('button', {
      class: 'iconbtn danger', type: 'button', 'data-st-delete': true, 'data-tip': label,
      'aria-label': label, disabled: this.locked,
    }, icon('trash'));
  }

  /* Header chip: how many issues the element has, red with an error. */
  issueChip(own) {
    if (!own.length) return null;
    const e = own.filter(([k]) => k === 'error').length;
    const w = own.length - e;
    const text = [e ? plural(e, 'error') : null, w ? plural(w, 'warning') : null].filter(Boolean).join(', ');
    return el('span', { class: `st-ins-issues ${e ? 'is-error' : 'is-warning'}`, 'data-tip': text, 'aria-label': text },
      icon(e ? 'alert' : 'info'), String(own.length));
  }

  group(title, body, aside) {
    return el('section', { class: 'st-group' },
      el('div', { class: 'st-group-head' }, el('h3', { text: title }), aside),
      body);
  }

  field(label, input, help, feedback) {
    const control = input.matches('input, select, textarea') ? input : input.querySelector('input, select, textarea');
    if (control && !control.id) {
      control.id = `st-in-${control.getAttribute('data-f') || control.getAttribute('data-lf')}`;
    }
    return el('div', { class: 'st-field' },
      el('label', { class: 'form-label', for: control ? control.id : null, text: label }),
      input, feedback, help ? el('div', { class: 'form-text', text: help }) : null);
  }

  input(attrs) {
    return el('input', { class: 'form-control', autocomplete: 'off', disabled: this.locked, ...attrs });
  }

  /* ---------- nothing selected: the lab ---------- */

  summary() {
    // The counts of the last validation (server `summary.counts`); none before it answers.
    const counts = this.overview ? this.overview.counts : null;
    const stats = counts ? el('div', { class: 'st-stats' }) : null;
    for (const [key, one, many, ic] of counts ? GROUPS : []) {
      const n = counts[key];
      stats.append(el('div', { class: 'st-stat' }, icon(ic), el('b', { text: String(n) }), el('span', { text: n === 1 ? one : many })));
    }
    if (counts) {
      const nl = counts.links;
      stats.append(el('div', { class: 'st-stat' }, icon('cable'), el('b', { text: String(nl) }), el('span', { text: nl === 1 ? 'link' : 'links' })));
    }
    const list = el('dl');
    // A read-only topology lists only what can still be done (no instruction for the rest).
    const rows = this.locked ? [
      ['Select several', 'Shift + click'],
      ...(this.forwardsOnly ? [['Undo, redo', 'Ctrl + Z, Ctrl + Y'], ['Save the port forwards', 'Ctrl + S']] : []),
    ] : [
      ['Add a node', 'Drag it from the palette'],
      ['Cable two nodes', 'Shift + click one, then click the other'],
      ['Cancel the link', 'Esc'],
      ['Select several', 'Ctrl + click'],
      ['Copy, paste nodes', 'Ctrl + C, Ctrl + V'],
      ['Delete the selection', 'Delete'],
      ['Undo, redo', 'Ctrl + Z, Ctrl + Y'],
      ['Save', 'Ctrl + S'],
    ];
    for (const [k, v] of rows) list.append(el('dt', { text: k }), el('dd', { text: v }));
    return [
      this.head('flask', 'navy', el('span', { class: 'ns-mono', text: this.config.lab.name }),
        this.config.can_write && !this.locked ? 'Nothing selected. Click a node or a link to edit it.'
          : 'Nothing selected. Click a node or a link to see it.'),
      el('div', { class: 'st-ins-body' }, stats, this.validationSummary(), this.labPacks(), this.memory(), this.mgmtSummary(),
        el('section', { class: 'st-keys' }, el('h3', { text: 'Shortcuts' }), list)),
    ];
  }

  /* The memory estimate of the last validation against the free memory of the host (server
     `summary.memory`, in MB; `percent` null while the host has not reported it). */
  memory() {
    if (!this.overview) return null;
    const { estimate_mb: mb, free_mb: free, percent: pct } = this.overview.memory;
    const text = el('div', { class: 'st-mem-txt' }, el('b', { class: 'ns-mono', text: `${gb(mb)} GB` }), ' estimated');
    let meter = null;
    if (pct !== null) {
      const step = pct ? Math.max(5, Math.round(pct / 5) * 5) : 0;
      meter = el('div', {
        class: 'bar', role: 'meter', 'aria-valuenow': String(pct), 'aria-valuemin': '0',
        'aria-valuemax': '100', 'aria-label': 'Memory estimate against the free memory of the host',
      }, el('i', { class: `${step ? `ns-w-${step}` : ''}${pct > 75 ? ' warn' : ''}` }));
      text.append(', ', el('span', { class: 'ns-mono', text: `${gb(free)} GB` }), ` free on ${this.config.host.name}`);
    } else {
      text.append(`; the free memory of ${this.config.host.name} is not reported yet`);
    }
    return this.group('Memory', el('div', { class: 'st-mem' }, meter, text));
  }

  mgmtSummary() {
    const mgmt = this.config.mgmt;
    const nodes = [...this.model.nodes.values()];
    const on = nodes.filter((n) => this.model.onMgmt(n));
    const off = nodes.filter((n) => !this.model.onMgmt(n));
    const kv = el('dl', { class: 'st-kv' },
      el('dt', { text: 'Subnet' }), el('dd', { class: 'ns-mono', text: mgmt.subnet || 'allocated at the first start' }));
    if (mgmt.gateway) kv.append(el('dt', { text: 'Gateway' }), el('dd', { class: 'ns-mono', text: mgmt.gateway }));
    const outbound = this.model.lab.mgmt_outbound !== false;
    const toggle = el('label', { class: 'st-switch form-switch' },
      el('input', { class: 'form-check-input', type: 'checkbox', role: 'switch', 'data-lab': 'mgmt_outbound', checked: outbound, disabled: this.locked }),
      el('span', {}, el('b', { text: 'Outbound access' }),
        el('small', { text: outbound ? 'Nodes reach the outside through the host.' : 'The network only reaches the nodes of this lab.' })));
    const rows = el('ul', { class: 'st-iplist' }, on.map((n) => {
      const fixed = n.mgmt_mode === 'fixed';
      return el('li', {},
        el('button', { type: 'button', class: 'st-linkish ns-mono', 'data-select-node': n.uid, text: n.name }),
        el('code', { class: 'st-ip', text: n.mgmt_ipv4 || 'at start' }),
        el('span', { class: fixed ? 'badge--blue' : 'badge--soft', text: fixed ? 'fixed' : 'auto' }));
    }));
    return this.group('Management network', [
      kv, toggle, on.length ? rows : el('p', { class: 'st-note', text: 'No node yet.' }),
      off.length ? el('p', { class: 'st-note' }, 'Not on it: ', off.map((n, i) => [i ? ', ' : '', el('code', { text: n.name })])) : null,
    ], el('span', { class: 'st-group-aside', text: plural(on.length, 'node') }));
  }

  /* Every issue of the topology with its element; a click selects the element. */
  validationSummary() {
    const list = this.issueList();
    if (!this.overview) return this.group('Validation', el('p', { class: 'st-note', text: 'Validating…' }));
    const { errors, warnings } = this.overview;
    const aside = el('span', { class: 'st-group-aside', text: `${plural(errors, 'error')}, ${plural(warnings, 'warning')}` });
    if (!list) {
      return this.group('Validation', el('p', { class: 'st-note', 'data-valid': true, text: 'No error, no warning.' }), aside);
    }
    return this.group('Validation', [
      errors && this.config.can_write && !this.locked ? el('p', { class: 'st-note', text: 'The lab can be saved with errors, not started.' }) : null,
      list,
    ], aside);
  }

  /* The issues as a list of buttons that select their element, null without any issue: issues
     of an element deleted since the last validation are gone with it. */
  issueList() {
    const all = [...pairs(this.issues.errors, 'error'), ...pairs(this.issues.warnings, 'warning')];
    // Nodes sharing a name get "r1 (1 of 2)", so that each row tells which one it is.
    const named = new Map();
    for (const n of this.model.nodes.values()) named.set(n.name, [...(named.get(n.name) || []), n]);
    const nodeName = (node) => {
      const same = named.get(node.name) || [];
      return same.length > 1 ? `${node.name} (${same.indexOf(node) + 1} of ${same.length})` : node.name;
    };
    const list = el('ul', { class: 'st-issue-list' });
    for (const [kind, issue] of all) {
      const at = issue.target.indexOf(':');
      const type = at < 0 ? issue.target : issue.target.slice(0, at);
      const item = at < 0 ? null : this.model.findByPayloadId(type, issue.target.slice(at + 1));
      if (at >= 0 && !item) continue;
      const where = !item ? 'Lab' : type === 'node' ? nodeName(item) : type === 'stack' ? item.name : this.linkName(item);
      const row = el('button', {
        type: 'button', class: `st-issue st-issue--${kind}`, disabled: !item,
        'data-select-node': item && type === 'node' ? item.uid : null,
        'data-select-link': item && type === 'link' ? item.uid : null,
        'data-select-stack': item && type === 'stack' ? item.uid : null,
      }, icon(kind === 'error' ? 'alert' : 'info'),
      el('span', { class: 'st-issue-where ns-mono', text: where }),
      el('span', { class: 'st-issue-text', text: issue.message }));
      list.append(el('li', {}, row));
    }
    return list.childElementCount ? list : null;
  }

  /* The validation box the Validate button opens over the canvas
     (`#st-issues`): the counts, the memory estimate, what the server says about a start (its
     `summary.verdict`), then every issue. */
  checkBox() {
    const list = this.issueList();
    const s = this.overview;
    let counts = 'Validating…';
    if (s) {
      const free = s.memory.free_mb;
      const memory = `memory ${gb(s.memory.estimate_mb)}${free ? ` / ${gb(free)} GB free` : ' GB'}`;
      counts = `${plural(s.errors, 'error')}, ${plural(s.warnings, 'warning')} · ${memory}`;
    }
    const head = el('div', { class: 'st-check-head' },
      el('b', { text: 'Validation' }),
      el('span', { class: 'st-check-counts', text: counts }),
      el('span', { class: 'st-grow' }),
      el('button', { class: 'iconbtn', type: 'button', 'data-check-close': true, 'data-tip': 'Close', 'aria-label': 'Close the validation' }, icon('x')));
    if (!s) return [head, list];
    const verdict = s.verdict;
    const body = el('div', { class: `callout callout--${verdict.kind}`, 'data-check': verdict.check },
      icon(verdict.kind === 'danger' ? 'alert' : verdict.kind === 'success' ? 'check' : 'info'),
      el('div', {}, el('b', { text: verdict.title }), el('p', { text: verdict.text })));
    return [head, body, list];
  }

  linkName(link) {
    const a = this.model.node(link.a);
    const b = this.model.node(link.b);
    return `${a ? a.name : '?'}:${link.a_interface} to ${b ? b.name : '?'}:${link.b_interface}`;
  }

  /* ---------- stack instance ---------- */

  /* The panel of an instance: its stack, its members (a click selects one and draws the
     members), Expand or Collapse, and Delete for the whole instance. */
  stack(instance) {
    const def = this.model.stackDef(instance.stack);
    const members = this.model.membersOf(instance.uid);
    const own = this.issuesOf('stack', instance);
    // The issues of the members show here too: a collapsed instance hides its members.
    const memberIssues = members.flatMap((n) => this.issuesOf('node', n).map(([kind, issue]) => [kind, { ...issue, message: `${n.name}: ${issue.message}` }]));
    const tile = def && def.logo_url ? el('img', { src: def.logo_url, alt: '' }) : icon('layers');
    const head = el('header', { class: 'st-ins-head' },
      el('span', { class: 'st-ins-tile st-ins-tile--app' }, tile),
      el('div', { class: 'st-ins-id' },
        this.instanceName(instance, own),
        el('div', { class: 'st-ins-sub', text: def ? `Stack · ${def.name} · ${def.vendor}` : `Stack · ${instance.stack}` })),
      this.issueChip([...own, ...memberIssues]), this.deleteButton('Delete the instance and its members'));
    const list = el('ul', { class: 'st-stack-members' }, members.map((n) => {
      const own = this.issuesOf('node', n);
      const mark = own.some(([k]) => k === 'error') ? 'error' : own.length ? 'warning' : null;
      return el('li', {},
        el('button', { type: 'button', 'data-select-node': n.uid, class: mark ? `st-member--${mark}` : null },
          el('span', { class: 'ns-mono', text: n.name },
            mark ? el('i', { class: `st-tab-mark st-tab-mark--${mark}`, title: plural(own.length, 'issue') }) : null),
          el('small', { text: n.image_reference })));
    }));
    const expanded = this.model.expanded.has(instance.uid);
    const toggle = el('button', { class: 'btn btn-outline-secondary btn-sm', type: 'button', 'data-stack-toggle': instance.uid },
      icon(expanded ? 'minus' : 'plus'), expanded ? 'Collapse' : 'Expand');
    const login = def && def.login ? el('p', { class: 'form-text' }, 'Login of the tool: ', el('code', { text: def.login })) : null;
    const packs = this.instancePacks(instance);
    return [
      head,
      el('div', { class: 'st-ins-body' },
        this.callouts([...own, ...memberIssues]),
        this.group('Members', list, toggle),
        packs,
        login),
    ];
  }

  /* The instance name: a field while the lab can be edited, else a title. The members follow. */
  instanceName(instance, own) {
    if (this.locked) return el('div', { class: 'st-ins-title ns-mono', text: instance.name });
    const input = this.input({ class: 'form-control st-name ns-mono', 'data-instance-name': '1', value: instance.name, 'aria-label': 'Instance name' });
    return el('div', {}, input, this.feedback(own, 'name', input));
  }

  /* The Packs group of the inspector, drawn by the server (StudioPacksView): packs are saved
     at once, for the whole lab, so they are not part of the topology edited here. One group per
     panel (`lab`, a saved instance by id, an instance not saved yet by stack), kept in the
     page (#st-packs-park) while another panel shows: htmx reads it again after a change of the
     packs (lab-action) or a save (packs-reload). Null outside a page (unit tests). */
  packsBox(key, query = '') {
    const park = typeof document === 'undefined' ? null : document.getElementById('st-packs-park');
    if (!park) return null;
    let box = park.querySelector(`[data-packs-box="${CSS.escape(key)}"]`);
    if (!box && query && window.htmx) {
      box = el('section', {
        class: 'st-group', 'data-packs-box': key, 'hx-get': `${this.config.urls.packs}?${query}`,
        'hx-trigger': 'load, lab-action from:body, packs-reload', 'hx-swap': 'innerHTML',
      });
      park.append(box);
      window.htmx.process(box);
    }
    return box;
  }

  /* The packs of a stack instance: those of a saved one by its id, else those of its stack. */
  instancePacks(instance) {
    const saved = !String(instance.id).startsWith('new-');
    const query = saved ? `instance=${encodeURIComponent(instance.id)}` : `stack=${encodeURIComponent(instance.stack)}`;
    return this.packsBox(saved ? `instance-${instance.id}` : `stack-${instance.stack}`, query);
  }

  labPacks() {
    return this.packsBox('lab');
  }

  /* Put the Packs groups shown back in the page before the inspector is drawn again. */
  parkPacks() {
    const park = typeof document === 'undefined' ? null : document.getElementById('st-packs-park');
    if (park) park.append(...this.root.querySelectorAll('[data-packs-box]'));
  }

  /* After a save the instances have their ids and may have changed: the groups of the
     instances go, the one of the lab reads itself again. */
  packsSaved() {
    const park = typeof document === 'undefined' ? null : document.getElementById('st-packs-park');
    if (!park) return;
    this.parkPacks();
    for (const box of park.querySelectorAll('[data-packs-box]')) {
      if (box.dataset.packsBox === 'lab') window.htmx.trigger(box, 'packs-reload');
      else box.remove();
    }
  }

  /* ---------- node ---------- */

  node(node) {
    const t = this.model.template(node.template);
    const category = (t && t.category) || 'router';
    const tabs = ['general', 'network', 'access', ...(category === 'app' ? ['volumes'] : [])];
    if (!tabs.includes(this.tab)) this.tab = 'general';
    const own = this.issuesOf('node', node);
    const instance = this.model.instanceOf(node);
    const name = this.input({ class: 'form-control st-name ns-mono', 'data-f': 'name', value: node.name, 'aria-label': 'Node name' });
    if (instance) name.disabled = true;
    const nameIssues = this.feedback(own, 'name', name);
    const sub = el('span', {}, t ? t.name : node.template, ' ', el('code', { text: t ? t.kind : '' }));
    const counts = {
      network: this.model.usedInterfaces(node.uid).size,
      access: node.forwards.filter((f) => !f.removed).length,
      volumes: (node.volumes || []).length,
    };
    const labels = { general: 'General', network: 'Network', access: 'Access', volumes: 'Volumes' };
    const nav = el('nav', { class: 'tabs st-ins-tabs', role: 'tablist', 'aria-label': 'Node properties' }, tabs.map((key) => {
      const mine = own.filter(([, i]) => i.field !== 'name' && (fieldTab(i.field) || 'general') === key);
      const mark = mine.some(([k]) => k === 'error') ? 'error' : mine.length ? 'warning' : null;
      return el('button', {
        type: 'button', role: 'tab', 'data-itab': key, 'aria-selected': String(this.tab === key),
        class: this.tab === key ? 'tab active' : 'tab',
      }, labels[key], key in counts ? el('span', { class: 'cnt', text: String(counts[key]) }) : null,
      mark ? el('i', { class: `st-tab-mark st-tab-mark--${mark}`, title: mark === 'error' ? 'Errors' : 'Warnings' }) : null);
    }));
    let body;
    if (this.tab === 'general') body = [this.callouts(own.filter(([, i]) => !fieldTab(i.field))), this.general(node, t, own)];
    else if (this.tab === 'network') body = [this.faceplate(node), this.mgmtNode(node, !!t && !t.mgmt_always, own)];
    else if (this.tab === 'volumes') body = this.volumes(node, own);
    else body = this.forwards(node, own);
    const memberNote = instance ? el('div', { class: 'callout callout--info st-member-note' }, icon('layers'),
      el('div', {}, el('p', {}, `Member ${node.stack_member} of `,
        el('a', { href: '#', 'data-select-stack': instance.uid, text: instance.name }),
        '. Its name follows the instance; delete the instance to delete it.'))) : null;
    const remove = instance ? null : this.deleteButton('Delete node');
    return [
      this.head(categoryIcon(category), category, name, sub, remove, this.issueChip(own)),
      nameIssues ? el('div', { class: 'st-ins-name-issues' }, nameIssues) : null,
      memberNote,
      nav,
      el('div', { class: 'st-ins-body', role: 'tabpanel', 'data-tab': this.tab }, body),
    ];
  }

  /* Images a node can take, as the server lists them: for this node in the last
     validation (`summary.image_choices`), else for a new node of its template. The image the
     node has is shown first while the server has not listed it (a node just added). A node
     without an image (its template has none yet) starts on an empty "Choose an image". */
  imageOptions(node, t) {
    const own = this.overview && this.overview.image_choices ? this.overview.image_choices[`node:${node.id}`] : null;
    const refs = [...(own || (t ? t.image_choices : []))];
    if (node.image_reference && !refs.includes(node.image_reference)) refs.unshift(node.image_reference);
    if (!node.image_reference) refs.unshift('');
    return refs;
  }

  /* "Boots with" as the server lists it (studio.startup_options): for a stored node
     (config `startup`), else for a new node of its template. A fixed choice (an app) shows the
     node's own value; a version the list no longer has stays, so it can be changed. */
  startupOptions(node, t) {
    const current = node.startup_choice === 'version' ? `version:${node.startup_version}` : node.startup_choice;
    const own = typeof node.id === 'number' ? (this.config.startup || {})[String(node.id)] : null;
    const s = own || (t ? t.startup : null) || { options: [], help: null, fixed: false };
    let options = s.options.map((o) => [o.value, o.label]);
    if (s.fixed) {
      options = [[current, options.length ? options[0][1] : '']];
    } else if (!options.some(([value]) => value === current)) {
      options.splice(Math.max(0, options.length - 1), 0, [current, 'A version that is no longer saved']);
    }
    return { options, current, help: s.help, fixed: s.fixed };
  }

  /* Choices of the node "Icon": the default first (the template icon, or the stack member
     one), then the built-in types and the template custom icons (studio config `icons`). A
     value the list no longer has (custom icon removed) stays, so it can be changed back. */
  iconOptions(node, t) {
    const options = [['', `Template default${t ? ` (${t.name})` : ''}`], ...(this.config.icons || [])];
    if (node.icon && !options.some(([value]) => value === node.icon)) options.push([node.icon, `${node.icon} (removed)`]);
    return options;
  }

  general(node, t, own) {
    // A long reference is cut at the inspector width (about 32 characters at its narrowest):
    // the tooltip and, for a long one, the line under the select give it whole.
    const image = el('select', { class: 'form-select ns-mono st-image', 'data-f': 'image_reference', title: node.image_reference, disabled: this.locked },
      this.imageOptions(node, t).map((ref) => el('option', { value: ref, text: ref || 'Choose an image', title: ref, selected: ref === node.image_reference })));
    const imageFull = (node.image_reference || '').length > 32
      ? el('div', { class: 'st-image-full ns-mono', text: node.image_reference }) : null;
    const startup = this.startupOptions(node, t);
    const boot = el('select', { class: 'form-select', 'data-f': 'startup', disabled: this.locked || startup.fixed },
      startup.options.map(([value, label]) => el('option', { value, text: label, selected: value === startup.current })));
    const cpuInput = this.input({ class: 'form-control ns-mono', 'data-f': 'cpu', value: String(node.cpu), inputmode: 'decimal' });
    // A memory typed that is not a number stays as typed until fixed (the server reports it).
    const memory = typeof node.memory_mb === 'string' ? node.memory_mb : gb(node.memory_mb);
    const memInput = this.input({ class: 'form-control ns-mono', 'data-f': 'memory_mb', value: memory, inputmode: 'decimal' });
    const label = this.input({ 'data-f': 'label', value: node.label || '', placeholder: 'Shown next to the name' });
    const iconSelect = el('select', { class: 'form-select', 'data-f': 'icon', disabled: this.locked },
      this.iconOptions(node, t).map(([value, text]) => el('option', { value, text, selected: value === (node.icon || '') })));
    const envCount = entries(node.env);
    const env = el('textarea', {
      class: 'form-control ns-mono', rows: '3', 'data-f': 'env', placeholder: 'KEY=value, one per line',
      'aria-label': 'Environment variables', disabled: this.locked, autocomplete: 'off',
    });
    env.value = formatEnv(node.env);
    const execCount = entries(node.exec);
    const exec = el('textarea', {
      class: 'form-control ns-mono', rows: '3', 'data-f': 'exec', placeholder: 'One command per line',
      'aria-label': 'Exec commands', disabled: this.locked, autocomplete: 'off',
    });
    exec.value = formatExec(node.exec);
    return [
      this.group('Software', [
        this.field('Image', image, null, [imageFull, this.feedback(own, 'image_reference', image)]),
        this.field('Boots with', boot, startup.help, this.feedback(own, 'startup_version', boot)),
      ]),
      this.group('Resources', el('div', { class: 'st-pair' },
        this.field('CPU', el('div', { class: 'input-group' }, cpuInput, el('span', { class: 'input-group-text', text: 'vCPU' })),
          null, this.feedback(own, 'cpu', cpuInput)),
        this.field('Memory', el('div', { class: 'input-group' }, memInput, el('span', { class: 'input-group-text', text: 'GB' })),
          null, this.feedback(own, 'memory_mb', memInput)))),
      this.group('On the canvas', [
        this.field('Label', label, null, this.feedback(own, 'label', label)),
        this.field('Icon', iconSelect, null, this.feedback(own, 'icon', iconSelect)),
      ]),
      el('details', { class: 'st-more', open: envCount > 0 || own.some(([, i]) => i.field === 'env') },
        el('summary', {}, icon('chev'), 'Environment variables',
          envCount ? el('span', { class: 'cnt', text: String(envCount) }) : el('span', { class: 'st-more-none', text: 'none' })),
        env, this.feedback(own, 'env', env)),
      el('details', { class: 'st-more', open: execCount > 0 || own.some(([, i]) => i.field === 'exec') },
        el('summary', {}, icon('chev'), 'Exec commands',
          execCount ? el('span', { class: 'cnt', text: String(execCount) }) : el('span', { class: 'st-more-none', text: 'none' })),
        exec, el('div', { class: 'form-text', text: 'Run in the node by containerlab once it is up, in order, at each start.' }),
        this.feedback(own, 'exec', exec)),
      this.advancedSection(node, t, own),
      this.filesSection(node, own),
    ];
  }

  /* A collapsible section that stays open across redraws once the user opened it. */
  section(key, title, count, open, ...body) {
    const shown = open || this.openSections.has(key);
    return el('details', { class: 'st-more', 'data-section': key, open: shown },
      el('summary', {}, icon('chev'), title,
        count ? el('span', { class: 'cnt', text: String(count) }) : el('span', { class: 'st-more-none', text: 'none' })),
      body);
  }

  /* Advanced: containerlab parameters of the node. Empty type, login and
     license follow the template. */
  advancedSection(node, t, own) {
    const fields = ['type', 'credentials', 'license', 'entrypoint', 'cmd', 'startup_delay', 'stages',
      'enforce_startup_config', 'suppress_startup_config', 'advanced'];
    const credentials = node.credentials || {};
    const set = [node.type, credentials.username, node.license, node.entrypoint, node.cmd, node.startup_delay,
      Object.keys(node.stages || {}).length, node.enforce_startup_config, node.suppress_startup_config,
      typeof node.advanced === 'string' ? node.advanced : Object.keys(node.advanced || {}).length].filter(Boolean).length;
    const issues = own.some(([, i]) => fields.includes(String(i.field || '').split('.')[0]));
    const type = this.input({ class: 'form-control ns-mono', 'data-f': 'type', value: node.type || '', placeholder: (t && t.type) || 'Kind default' });
    const user = this.input({ class: 'form-control ns-mono', 'data-f': 'credentials_username', value: credentials.username || '', placeholder: (t && t.credentials_username) || 'Template default', 'aria-label': 'Username' });
    const password = this.input({ class: 'form-control ns-mono', 'data-f': 'credentials_password', value: credentials.password || '', placeholder: 'Password', 'aria-label': 'Password' });
    const login = credentials.username ? `${credentials.username}${credentials.password ? ` / ${credentials.password}` : ''}` : (t && t.login) || 'none';
    const licenseNow = node.license
      ? el('div', { class: 'st-row' }, el('code', { text: `${node.license.filename || 'license'}${node.license.content !== undefined ? ' · sent on save' : ' · stored encrypted'}` }),
        el('button', { class: 'iconbtn danger', type: 'button', 'data-license-del': '1', 'data-tip': 'Remove', 'aria-label': 'Remove the license of the node', disabled: this.locked }, icon('x')))
      : el('p', { class: 'st-note', text: t && t.has_license ? 'Template license.' : 'No license.' });
    const licenseFile = el('input', { class: 'form-control', type: 'file', id: 'st-license-file', 'aria-label': 'License file', disabled: this.locked });
    const entrypoint = this.input({ class: 'form-control ns-mono', 'data-f': 'entrypoint', value: node.entrypoint || '', placeholder: 'Image default' });
    const cmd = this.input({ class: 'form-control ns-mono', 'data-f': 'cmd', value: node.cmd || '', placeholder: 'Image default' });
    const delay = this.input({ class: 'form-control ns-mono', 'data-f': 'startup_delay', value: String(node.startup_delay ?? 0), inputmode: 'numeric' });
    const waitFor = el('textarea', { class: 'form-control ns-mono', rows: '2', 'data-f': 'stages', placeholder: 'r1:healthy', 'aria-label': 'Wait for', disabled: this.locked, autocomplete: 'off' });
    waitFor.value = formatWaitFor(node.stages);
    const sw = (field, label, help) => el('label', { class: 'st-switch form-switch' },
      el('input', { class: 'form-check-input', type: 'checkbox', role: 'switch', 'data-f': field, checked: !!node[field], disabled: this.locked }),
      el('span', {}, el('b', { text: label }), el('small', { text: help })));
    const advanced = el('textarea', { class: 'form-control ns-mono', rows: '4', 'data-f': 'advanced', placeholder: 'labels:\n  team: noc\nshm-size: 512MB', 'aria-label': 'Other containerlab keys', disabled: this.locked, autocomplete: 'off' });
    advanced.value = formatAdvanced(node.advanced);
    return this.section('advanced', 'Advanced', set, issues,
      this.field('Type', type, 'The containerlab type of the node. Empty: the template default.', this.feedback(own, 'type', type)),
      el('div', { class: 'st-field' }, el('span', { class: 'form-label', text: 'Login' }),
        el('div', { class: 'st-pair' }, user, password), this.feedback(own, 'credentials', user),
        el('div', { class: 'form-text', text: `The containerlab credentials of the node. Shown to users: ${login}.` })),
      el('div', { class: 'st-field' }, el('span', { class: 'form-label', text: 'License file' }), licenseNow, licenseFile,
        this.feedback(own, 'license', licenseFile),
        el('div', { class: 'form-text', text: 'Replaces the template license. Stored encrypted, written in the lab folder at start only.' })),
      el('div', { class: 'st-pair' },
        this.field('Entrypoint', entrypoint, null, this.feedback(own, 'entrypoint', entrypoint)),
        this.field('Command', cmd, null, this.feedback(own, 'cmd', cmd))),
      this.field('Startup delay (s)', delay, null, this.feedback(own, 'startup_delay', delay)),
      this.field('Wait for', waitFor, 'One per line: node:stage (create, create-links, configure, healthy, exit). This node is created once that node reaches the stage.', this.feedback(own, 'stages', waitFor)),
      sw('enforce_startup_config', 'Enforce the startup configuration', 'Also set when a saved version is chosen.'),
      sw('suppress_startup_config', 'Suppress the startup configuration', 'Boots without one (zero-touch provisioning).'),
      this.feedback(own, 'enforce_startup_config', null), this.feedback(own, 'suppress_startup_config', null),
      this.field('Other containerlab keys', advanced, 'YAML or JSON: user, labels, sysctls, devices, cap-add, shm-size, dns, restart-policy, healthcheck, aliases, mgmt-ipv6.', this.feedback(own, 'advanced', advanced)));
  }

  /* Files of the node: written in the lab folder at start and bound into the
     container at their path, read-only by default. No host path is ever given. */
  filesSection(node, own) {
    const files = node.files || [];
    const rows = files.map((f) => {
      const issues = this.feedback(own, `files.${f.id}`, null);
      let editor = null;
      if (f.encoding === 'text') {
        const area = el('textarea', { class: 'form-control ns-mono', rows: '4', 'data-file-content': String(f.id), 'aria-label': `Content of ${f.name}`, disabled: this.locked, autocomplete: 'off' });
        area.value = f.content || '';
        editor = el('details', { class: 'st-file-edit', 'data-section': `file-${f.id}`, open: this.openSections.has(`file-${f.id}`) },
          el('summary', { text: 'Edit the content' }), area);
      }
      return el('li', { 'data-file': String(f.id), class: issues ? 'has-issues' : null },
        el('div', { class: 'st-row' },
          el('code', { class: 'st-vol-name', text: f.name }),
          el('span', { class: 'st-fw-to' }, el('code', { text: f.path }),
            el('small', { text: `${formatBytes(fileSize(f))}${f.encoding === 'base64' ? ', binary' : ''}, ${f.read_only ? 'read-only' : 'read-write'}` })),
          el('button', { class: 'iconbtn danger', type: 'button', 'data-file-del': String(f.id), 'data-tip': 'Remove', 'aria-label': `Remove file ${f.name}`, disabled: this.locked }, icon('x'))),
        editor, issues);
    });
    const add = el('div', { class: 'st-vol-add' },
      el('input', { class: 'form-control ns-mono', id: 'st-file-name', placeholder: 'launch.py', autocomplete: 'off', 'aria-label': 'File name', disabled: this.locked }),
      el('input', { class: 'form-control ns-mono', id: 'st-file-path', placeholder: '/launch.py', autocomplete: 'off', 'aria-label': 'Path in the container', disabled: this.locked }),
      el('button', { class: 'btn btn-outline-secondary', type: 'button', id: 'st-file-add', disabled: this.locked }, icon('plus'), 'Add'));
    const upload = el('input', { class: 'form-control', type: 'file', id: 'st-file-upload', 'aria-label': 'Content of the new file', disabled: this.locked });
    const rw = el('label', { class: 'form-check' }, el('input', { class: 'form-check-input', type: 'checkbox', id: 'st-file-rw', disabled: this.locked }),
      el('span', { class: 'form-check-label', text: 'Read-write' }));
    return this.section('files', 'Files', files.length, files.length > 0 || own.some(([, i]) => String(i.field || '').startsWith('files')),
      this.feedback(own, 'files', null),
      rows.length ? el('ul', { class: 'st-fws' }, rows) : el('p', { class: 'st-note', text: 'No file.' }),
      add, upload, rw,
      el('p', { class: 'st-note', text: `Pick a file to upload it (${formatBytes(this.config.max_file_bytes)} at most), or add an empty text file and edit it. Written in the lab folder at each start and bound at its path in the container.` }));
  }

  /* The faceplate: one port per interface of the template, filled when cabled. A click on a
     cabled port selects its link. */
  faceplate(node) {
    const peers = new Map();
    for (const l of this.model.linksOf(node.uid)) {
      if (l.a === node.uid) peers.set(l.a_interface, { link: l.uid, peer: this.model.node(l.b), pi: l.b_interface });
      if (l.b === node.uid) peers.set(l.b_interface, { link: l.uid, peer: this.model.node(l.a), pi: l.a_interface });
    }
    const all = this.model.interfaces(node);
    const ports = all.map((name, k) => {
      const m = peers.get(name);
      const tip = m ? `${name} to ${m.peer.name}:${m.pi}` : `${name}, free`;
      return el('button', {
        type: 'button', class: `st-port${m ? ' is-used' : ''}`, 'data-port-link': m ? m.link : null,
        'data-port': name, tabindex: m ? null : '-1', 'data-tip': tip, 'aria-label': tip,
      }, el('span', { text: String(k + 1) }));
    });
    const used = all.filter((name) => peers.has(name));
    const list = used.map((name) => {
      const m = peers.get(name);
      return el('li', {}, el('button', { type: 'button', 'data-port-link': m.link },
        el('code', { text: name }), el('span', { class: 'st-wire' }), el('code', { text: m.peer.name }),
        el('code', { class: 'st-muted', text: m.pi })));
    });
    return this.group('Interfaces', [
      el('div', { class: 'st-face' }, ports),
      list.length ? el('ul', { class: 'st-cables' }, list) : el('p', { class: 'st-note', text: 'No cable yet. Shift + click this node, then the other end, to connect it.' }),
    ], el('span', { class: 'st-group-aside', text: `${used.length} of ${all.length} cabled` }));
  }

  mgmtNode(node, isApp, own) {
    const parts = [];
    const on = this.model.onMgmt(node);
    if (!isApp) {
      parts.push(el('p', { class: 'st-note', text: 'Always on for routers and firewalls: NetStudio reaches them through it.' }));
    } else {
      const sw = el('input', { class: 'form-check-input', type: 'checkbox', role: 'switch', 'data-f': 'mgmt_on', checked: on, disabled: this.locked });
      parts.push(el('label', { class: 'st-switch form-switch' }, sw,
        el('span', {}, el('b', { text: 'On the management network' }),
          el('small', { text: on ? 'Reaches the routers through their management interface.' : 'Data links only: no port forwards, no outbound access.' }))));
      parts.push(this.feedback(own, 'mgmt_on', null));
    }
    if (on) {
      const fixed = node.mgmt_mode === 'fixed';
      const seg = el('div', { class: 'seg st-seg', role: 'group', 'aria-label': 'Address mode' },
        el('button', { type: 'button', 'data-mgmode': 'auto', class: fixed ? null : 'active', 'aria-pressed': String(!fixed), disabled: this.locked, text: 'Auto' }),
        el('button', { type: 'button', 'data-mgmode': 'fixed', class: fixed ? 'active' : null, 'aria-pressed': String(fixed), disabled: this.locked, text: 'Fixed' }));
      const input = fixed ? this.input({ class: 'form-control ns-mono', 'data-f': 'mgmt_ipv4', value: node.mgmt_ipv4 || '', 'aria-label': 'Fixed IPv4 address', placeholder: 'IPv4 address' }) : null;
      const value = input || el('code', { class: 'st-ip st-ip--big', text: node.mgmt_ipv4 || 'allocated at start' });
      parts.push(el('div', { class: 'st-addr' }, seg, value));
      parts.push(this.feedback(own, 'mgmt_ipv4', input));
      const mgmt = this.config.mgmt;
      let note = 'Kept from one run to the next.';
      if (fixed && mgmt.subnet) note = `In ${mgmt.subnet}, not ${mgmt.gateway} (the gateway).`;
      else if (fixed) note = `The subnet is not chosen yet: the first start takes the /${mgmt.prefix_len} of the pool ${mgmt.pool} that holds this address, if no other lab uses it. Not its first address (the gateway).`;
      parts.push(el('p', { class: 'st-note', text: note }));
    }
    return this.group('Management network', parts);
  }

  forwards(node, own) {
    const off = !this.model.onMgmt(node);
    // Off the management network no forward can be added, but those left must be removable:
    // validation asks for their removal.
    const writable = !this.locked || this.forwardsOnly;
    const editable = !off && writable;
    const host = this.config.host;
    const rows = node.forwards.map((f) => {
      const to = f.host_port ? `${host.address}:${f.host_port}` : 'host port allocated on save';
      const badge = f.status === 'pending_add' ? el('span', { class: 'badge--amber', text: 'Pending' })
        : f.status === 'pending_remove' ? el('span', { class: 'badge--rose', text: 'Pending removal' }) : null;
      const removable = writable && f.status !== 'pending_remove';
      // The issues of this rule (field `forwards.<id>`) go on its row.
      const issues = this.feedback(own, `forwards.${f.id}`, null);
      return el('li', { 'data-forward': String(f.id), class: issues ? 'has-issues' : null },
        el('div', { class: 'st-row' },
          el('code', { class: 'st-fw-port' }, String(f.node_port), el('small', { text: `/${f.protocol}` })),
          // The state badge goes under the address, which keeps the row width (no cut address).
          el('span', { class: 'st-fw-to' }, el('code', { text: to, title: to }), el('small', { text: f.description || 'No description' }), badge),
          el('button', {
            class: 'iconbtn danger', type: 'button', 'data-fw-del': String(f.id), 'data-tip': 'Remove',
            'aria-label': `Remove ${f.node_port}/${f.protocol}`, disabled: !removable,
          }, icon('x'))),
        issues);
    });
    const d = !editable;
    // The management services of the template: ticked when the node forwards their port;
    // ticking adds the rule, unticking removes it.
    const t = this.model.template(node.template);
    const services = (t && t.services) || [];
    const live = node.forwards.filter((f) => !f.removed && f.status !== 'pending_remove');
    const svcs = services.length ? el('div', { class: 'st-svcs', role: 'group', 'aria-label': 'Management services' },
      services.map((sv) => {
        const on = live.some((f) => String(f.node_port) === String(sv.port) && f.protocol === sv.protocol);
        return el('label', { class: 'st-svc' },
          el('input', { class: 'form-check-input', type: 'checkbox', 'data-svc': sv.service, checked: on, disabled: d }),
          el('span', { text: sv.label }), el('small', { class: 'ns-mono', text: `${sv.port}/${sv.protocol}` }));
      })) : null;
    const add = el('div', { class: 'st-fw-add' },
      el('input', { class: 'form-control ns-mono', id: 'st-fw-port', placeholder: 'Port', autocomplete: 'off', inputmode: 'numeric', 'aria-label': 'Node port', disabled: d }),
      el('select', { class: 'form-select', id: 'st-fw-proto', 'aria-label': 'Protocol', disabled: d },
        el('option', { value: 'tcp', text: 'tcp' }), el('option', { value: 'udp', text: 'udp' })),
      el('input', { class: 'form-control', id: 'st-fw-desc', placeholder: 'Name', autocomplete: 'off', 'aria-label': 'Description', disabled: d }),
      el('button', { class: 'btn btn-outline-secondary', type: 'button', id: 'st-fw-add', disabled: d }, icon('plus'), 'Add'));
    let note = `Host port taken from the ${host.name} range (${host.port_range}), published by Docker at the next start.`;
    if (this.forwardsOnly) note = null;
    else if (this.locked) note = 'Read-only: the port forwards cannot change.';
    return this.group('Port forwards', [
      off ? el('div', { class: 'callout callout--warning' }, icon('alert'), el('div', {}, el('p', { text: rows.length ? 'This app is off the management network: port forwards cannot reach it. Remove them, or turn the network back on.' : 'This app is off the management network: port forwards cannot reach it.' }))) : null,
      this.feedback(own, 'forwards', null),
      svcs,
      rows.length ? el('ul', { class: `st-fws${off ? ' is-off' : ''}` }, rows) : el('p', { class: 'st-note', text: 'No port forward.' }),
      add,
      off || !note ? null : el('p', { class: 'st-note', text: note }),
    ]);
  }

  /* App volumes: Docker volumes on the host, kept across stops and redeploys. */
  volumes(node, own) {
    const host = this.config.host.name;
    const rows = (node.volumes || []).map((v) => {
      let state = 'Created empty at the next start';
      if (v.on_host) state = v.size_bytes != null ? `${formatBytes(v.size_bytes)} on ${host}` : `On ${host}, size not reported yet`;
      // The issues of this volume (field `volumes.<id>`) go on its row.
      const issues = this.feedback(own, `volumes.${v.id}`, null);
      return el('li', { 'data-volume': String(v.id), class: issues ? 'has-issues' : null },
        el('div', { class: 'st-row' },
          el('code', { class: 'st-vol-name', text: v.name }),
          el('span', { class: 'st-fw-to' }, el('code', { text: v.path }), el('small', { text: state })),
          el('button', { class: 'iconbtn danger', type: 'button', 'data-vol-del': String(v.id), 'data-tip': 'Remove', 'aria-label': `Remove volume ${v.name}`, disabled: this.locked }, icon('x'))),
        issues);
    });
    const add = el('div', { class: 'st-vol-add' },
      el('input', { class: 'form-control ns-mono', id: 'st-vol-name', placeholder: 'Name', autocomplete: 'off', 'aria-label': 'Volume name', disabled: this.locked }),
      el('input', { class: 'form-control ns-mono', id: 'st-vol-path', placeholder: '/var/lib/data', autocomplete: 'off', 'aria-label': 'Mount path', disabled: this.locked }),
      el('button', { class: 'btn btn-outline-secondary', type: 'button', id: 'st-vol-add', disabled: this.locked }, icon('plus'), 'Add'));
    const when = this.locked ? 'The lab is deployed: volumes change only while it is stopped.' : 'Removing a volume deletes its data when you save.';
    return this.group('Volumes', [
      this.feedback(own, 'volumes', null),
      rows.length ? el('ul', { class: 'st-fws' }, rows) : el('p', { class: 'st-note', text: 'No volume: the app starts from its image at each start after a stop.' }),
      add,
      el('p', { class: 'st-note', text: `Kept on ${host} when the lab stops, pauses or is redeployed, and when the image changes. ${when}` }),
    ]);
  }

  /* ---------- link ---------- */

  link(link) {
    const a = this.model.node(link.a);
    const b = this.model.node(link.b);
    const own = this.issuesOf('link', link);
    const end = (node, side) => {
      const field = `${side}_interface`;
      const current = link[field];
      const free = this.model.freeInterfaces(node.uid, link.uid);
      const names = free.includes(current) ? free : [current, ...free];
      const t = this.model.template(node.template);
      const select = el('select', { class: 'form-select ns-mono', 'data-lf': field, 'aria-label': `Interface of ${node.name}`, disabled: this.locked },
        names.map((name) => el('option', { value: name, text: name, selected: name === current })));
      return el('div', { class: 'st-end' },
        el('span', { class: 'st-end-ic' }, icon(categoryIcon(t && t.category))),
        el('button', { type: 'button', class: 'st-end-name st-linkish ns-mono', 'data-select-node': node.uid, text: node.name }),
        select, this.feedback(own, field, select));
    };
    const label = this.input({ 'data-lf': 'label', value: link.label || '', placeholder: 'Optional' });
    const mtu = this.input({ class: 'form-control ns-mono', 'data-lf': 'mtu', value: link.mtu == null ? '' : String(link.mtu), placeholder: 'Default', inputmode: 'numeric' });
    return [
      this.head('cable', 'link', el('span', { class: 'ns-mono', text: `${a.name} to ${b.name}` }),
        'Point-to-point link. Only free interfaces are offered.', this.deleteButton('Delete link'), this.issueChip(own)),
      el('div', { class: 'st-ins-body' },
        this.callouts(own.filter(([, i]) => !LINK_FIELDS.includes(i.field))),
        el('div', { class: 'st-cable' }, end(a, 'a'), el('div', { class: 'st-cable-line', 'aria-hidden': 'true' }), end(b, 'b')),
        this.group('Options', el('div', { class: 'st-pair' },
          this.field('Label', label, null, this.feedback(own, 'label', label)),
          this.field('MTU', mtu, null, this.feedback(own, 'mtu', mtu))))),
    ];
  }

  several(nodes, links) {
    const parts = [];
    if (nodes.length) parts.push(plural(nodes.length, 'node'));
    if (links.length) parts.push(plural(links.length, 'link'));
    const names = el('ul', { class: 'st-sel-list' });
    for (const n of nodes) names.append(el('li', { class: 'ns-mono', text: n.name }));
    for (const l of links) names.append(el('li', { class: 'ns-mono', text: this.linkName(l) }));
    return [
      this.head('layers', 'navy', `${parts.join(', ')} selected`, 'Drag one of the nodes to move them together.',
        this.deleteButton('Delete the selection')),
      el('div', { class: 'st-ins-body' }, names),
    ];
  }

  /* ---------- events ---------- */

  bind() {
    this.root.addEventListener('toggle', (e) => {
      const key = e.target.dataset && e.target.dataset.section;
      if (!key) return;
      if (e.target.open) this.openSections.add(key);
      else this.openSections.delete(key);
    }, true);
    this.root.addEventListener('change', (e) => this.onChange(e.target));
    this.root.addEventListener('click', (e) => this.onClick(e));
    this.root.addEventListener('keydown', (e) => {
      if (e.key !== 'Enter') return;
      if (e.target.closest('.st-fw-add')) {
        e.preventDefault();
        this.addForward();
      } else if (e.target.closest('.st-vol-add') && e.target.closest('[data-section="files"]')) {
        e.preventDefault();
        this.addFile();
      } else if (e.target.closest('.st-vol-add')) {
        e.preventDefault();
        this.addVolume();
      } else if (e.target.matches('input[data-f], input[data-lf]')) {
        e.target.blur();
      }
    });
  }

  /* The uid of the only selected element of `kind`, or null. */
  current(kind) {
    const set = this.selection[kind];
    return set.size === 1 && this.selection.nodes.size + this.selection.links.size === 1 ? [...set][0] : null;
  }

  /* Run an edit of the model; an edit the model cannot make (StudioError) is refused with a
     toast. A value typed is never refused here: the server reports it on its field. After a
     typed field (`defer`) the panel is drawn again once the focus has moved (Tab), so the focus
     is kept on the next field. */
  edit(fn, change, defer = false) {
    let changed = false;
    try {
      changed = fn();
    } catch (e) {
      if (!(e instanceof StudioError)) throw e;
      this.hooks.toast(e.message, 'error');
    }
    if (changed) {
      this.dropIssues(change);
      this.hooks.edited(change);
    }
    if (defer) setTimeout(() => this.render(), 0);
    else this.render();
    return changed;
  }

  onChange(target) {
    if (target.dataset.svc !== undefined) {
      this.toggleService(target.dataset.svc, target.checked);
      return;
    }
    if (this.locked) return;
    const node = this.current('nodes');
    const link = this.current('links');
    if (target.dataset.instanceName !== undefined) {
      const uid = [...this.selection.stacks][0];
      if (uid) this.edit(() => this.model.renameInstance(uid, target.value), { stack: uid, field: 'name' }, true);
      return;
    }
    if (target.dataset.lab) {
      this.edit(() => this.model.setLabField(target.dataset.lab, target.checked), { lab: true, field: target.dataset.lab });
    } else if (target.id === 'st-license-file' && node) {
      this.readLicense(node, target);
    } else if (target.dataset.fileContent && node) {
      this.edit(() => this.model.setFileField(node, target.dataset.fileContent, 'content', target.value), { node, field: 'files' }, true);
    } else if (target.dataset.f && node) {
      const field = target.dataset.f;
      const value = target.type === 'checkbox' ? target.checked : target.value;
      this.edit(() => this.model.setNodeField(node, field, value), { node, field }, typed(target));
    } else if (target.dataset.lf && link) {
      const field = target.dataset.lf;
      this.edit(() => this.model.setLinkField(link, field, target.value), { link, field }, typed(target));
    }
  }

  onClick(e) {
    let item;
    if ((item = e.target.closest('[data-itab]'))) {
      this.tab = item.dataset.itab;
      this.render();
      return;
    }
    if ((item = e.target.closest('[data-select-instance]'))) {
      // The packs group names a saved instance by its id; one drawn in this session keeps its
      // client uid after the save.
      const instance = [...this.model.stacks.values()].find((i) => String(i.id) === item.dataset.selectInstance);
      if (instance) this.hooks.select([], [], [instance.uid]);
      return;
    }
    if ((item = e.target.closest('[data-port-link]'))) {
      this.hooks.select([], [item.dataset.portLink]);
      return;
    }
    if ((item = e.target.closest('[data-select-node]'))) {
      this.hooks.select([item.dataset.selectNode], []);
      return;
    }
    if ((item = e.target.closest('[data-select-stack]'))) {
      e.preventDefault();
      this.hooks.select([], [], [item.dataset.selectStack]);
      return;
    }
    if ((item = e.target.closest('[data-stack-toggle]'))) {
      if (this.hooks.toggleStack) this.hooks.toggleStack(item.dataset.stackToggle);
      return;
    }
    if ((item = e.target.closest('[data-pull-image]'))) {
      e.preventDefault();
      const reference = item.dataset.pullImage;
      this.setPull(reference, 'Looking in the registries…');
      this.hooks.pullImage(reference).then((answer) => {
        if (!answer || !answer.ok) this.setPull(reference, null);
      });
      return;
    }
    if ((item = e.target.closest('[data-select-link]'))) {
      this.hooks.select([], [item.dataset.selectLink]);
      return;
    }
    if (e.target.closest('[data-st-delete]')) {
      this.hooks.askDelete();
      return;
    }
    const node = this.current('nodes');
    if (!node) return;
    if ((item = e.target.closest('[data-mgmode]')) && !this.locked) {
      this.edit(() => this.model.setNodeField(node, 'mgmt_mode', item.dataset.mgmode), { node, field: 'mgmt_mode' });
    } else if ((item = e.target.closest('[data-fw-del]'))) {
      this.removeForward(node, item.dataset.fwDel);
    } else if (e.target.closest('#st-fw-add')) {
      this.addForward();
    } else if ((item = e.target.closest('[data-vol-del]')) && !this.locked) {
      this.removeVolume(node, item.dataset.volDel);
    } else if (e.target.closest('#st-vol-add')) {
      this.addVolume();
    } else if (e.target.closest('[data-license-del]') && !this.locked) {
      this.edit(() => this.model.removeLicense(node), { node, field: 'license' });
    } else if ((item = e.target.closest('[data-file-del]')) && !this.locked) {
      this.edit(() => this.model.removeFile(node, item.dataset.fileDel) !== null, { node, field: 'files' });
    } else if (e.target.closest('#st-file-add')) {
      this.addFile();
    }
  }

  /* Read a file picked in the browser (license, node file): the bytes, or null when none. A
     file over `limit` bytes (the server limit, studio config) is not read at all: `tooLarge`. */
  static readPicked(input, limit) {
    const file = input && input.files && input.files[0];
    if (!file) return Promise.resolve(null);
    if (file.size > limit) return Promise.resolve({ name: file.name, tooLarge: true });
    return file.arrayBuffer().then((buffer) => ({ name: file.name, bytes: new Uint8Array(buffer) }));
  }

  readLicense(node, input) {
    const limit = this.config.max_license_bytes;
    Panel.readPicked(input, limit).then((picked) => {
      if (!picked) return;
      const read = picked.tooLarge ? null : fileContent(picked.bytes);
      this.edit(() => {
        // Not read (too large) or not text: nothing the payload can carry.
        if (!read || read.encoding !== 'text') throw new StudioError(picked.tooLarge ? `License: the file is larger than ${formatBytes(limit)}.` : 'License: expected a text file.');
        return this.model.setLicense(node, { filename: picked.name, content: read.content });
      }, { node, field: 'license' });
    });
  }

  /* Add a node file: the picked file (its name by default), else an empty text file. */
  addFile() {
    const node = this.current('nodes');
    const name = this.root.querySelector('#st-file-name');
    if (!node || !name || name.disabled) return;
    const path = this.root.querySelector('#st-file-path').value;
    const readOnly = !this.root.querySelector('#st-file-rw').checked;
    const limit = this.config.max_file_bytes;
    Panel.readPicked(this.root.querySelector('#st-file-upload'), limit).then((picked) => {
      const value = { name: name.value || (picked ? picked.name : ''), path, read_only: readOnly };
      this.edit(() => {
        // A file too large is not read: it cannot be added.
        if (picked && picked.tooLarge) throw new StudioError(`File: larger than ${formatBytes(limit)}.`, 'content');
        return !!this.model.addFile(node, { ...value, ...(picked ? fileContent(picked.bytes) : {}) });
      }, { node, field: 'files' });
    });
  }

  removeForward(node, id) {
    if (this.locked && !this.forwardsOnly) return;
    const pending = this.forwardsOnly;
    const f = this.model.node(node).forwards.find((x) => String(x.id) === id);
    if (!f || !this.edit(() => this.model.removeForward(node, id, pending), { node, field: 'forwards' })) return;
    const rule = `${f.node_port}/${f.protocol}`;
    this.hooks.toast(f.removed ? `Removal of ${rule} is pending: it keeps working until the lab is redeployed. Save to record it.` : `Port forward ${rule} removed`);
  }

  /* Tick or untick a management service of the selected node: add or remove the forward
     of its port, as the Add button and the trash of a rule do. */
  toggleService(service, on) {
    const node = this.current('nodes');
    if (!node || (this.locked && !this.forwardsOnly)) return;
    const n = this.model.node(node);
    const t = this.model.template(n.template);
    const sv = ((t && t.services) || []).find((x) => x.service === service);
    if (!sv) return;
    const same = (f) => String(f.node_port) === String(sv.port) && f.protocol === sv.protocol;
    const rule = n.forwards.find((f) => !f.removed && f.status !== 'pending_remove' && same(f));
    const removing = n.forwards.find((f) => f.status === 'pending_remove' && same(f));
    if (on && !rule && removing && removing.restorable) {
      if (this.edit(() => this.model.restoreForward(node, String(removing.id)), { node, field: 'forwards' })) {
        this.hooks.toast(`${sv.label} kept: the removal of ${sv.port}/${sv.protocol} is cancelled`);
      }
    } else if (on && !rule && removing) {
      // A saved removal: the rule leaves at the next start, a second rule would only replace it.
      this.hooks.toast(`The removal of ${sv.port}/${sv.protocol} is saved: it applies at the next start.`);
      this.render();
    } else if (on && !rule) {
      const added = this.edit(() => !!this.model.addForward(node, { node_port: sv.port, protocol: sv.protocol, description: sv.label }, this.forwardsOnly),
        { node, field: 'forwards' });
      if (added) this.hooks.toast(`${sv.label} forwarded${this.forwardsOnly ? ' as pending. Save to record it.' : ', published at the next start'}`);
    } else if (!on && rule) {
      this.removeForward(node, String(rule.id));
    }
  }

  addForward() {
    const node = this.current('nodes');
    const port = this.root.querySelector('#st-fw-port');
    if (!node || !port || port.disabled) return;
    const protocol = this.root.querySelector('#st-fw-proto').value;
    const description = this.root.querySelector('#st-fw-desc').value;
    const value = { node_port: port.value, protocol, description };
    // Added as typed: the server reports a port it cannot read on the row of the rule.
    const added = this.edit(() => !!this.model.addForward(node, value, this.forwardsOnly),
      { node, field: 'forwards' });
    if (added) this.hooks.toast(this.forwardsOnly ? 'Port forward added as pending. Save to record it.' : 'Port forward added, published at the next start');
  }

  /* A volume created on the host has data there, deleted by the next save: ask first, naming
     it and its size. A volume never created goes at once. */
  removeVolume(node, id) {
    const n = this.model.node(node);
    const volume = n && n.volumes.find((v) => String(v.id) === String(id));
    if (!volume) return;
    if (!volume.on_host) {
      this.dropVolume(node, id);
      return;
    }
    const size = volume.size_bytes ? ` (${formatBytes(volume.size_bytes)})` : '';
    this.hooks.confirm({
      title: `Remove volume ${volume.name}`,
      text: `The data of ${n.name}:${volume.name}${size} is deleted from ${this.config.host.name} when you save. `
        + `The app keeps running on its image; the volume is created empty again only if you add it back.`,
      action: 'Remove',
      ok: () => this.dropVolume(node, id),
    });
  }

  dropVolume(node, id) {
    let removed = null;
    this.edit(() => (removed = this.model.removeVolume(node, id)) !== null, { node, field: 'volumes' });
    if (!removed) return;
    const data = removed.on_host ? `: its data on ${this.config.host.name} is deleted when you save` : '';
    this.hooks.toast(`Volume ${removed.name} removed${data}`);
  }

  addVolume() {
    const node = this.current('nodes');
    const name = this.root.querySelector('#st-vol-name');
    if (!node || !name || name.disabled) return;
    const path = this.root.querySelector('#st-vol-path').value;
    this.edit(() => !!this.model.addVolume(node, { name: name.value, path }), { node, field: 'volumes' });
  }
}
