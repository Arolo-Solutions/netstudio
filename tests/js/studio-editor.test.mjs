// Unit tests of the studio editor save (static/js/studio/editor.js), run by `make js-test` with
// `node --test`: the editor runs on a stub canvas, the PUT on a stub fetch.
import { test } from 'node:test';
import assert from 'node:assert/strict';

import { Editor } from '../../static/js/studio/editor.js';
import { StudioModel } from '../../static/js/studio/model.js';
import { serverTemplate } from './studio-fixtures.mjs';

globalThis.window = {};
globalThis.document = { cookie: '', body: { getAttribute: () => null, setAttribute: () => {} } };

const TEMPLATES = [
  {
    slug: 'srl', name: 'SRL', category: 'router', vendor: 'Nokia', kind: 'nokia_srlinux',
    netmap_type: 'router', default_image: 'ghcr.io/nokia/srlinux:25.7.1', if_pattern: 'e1-{n}',
    if_max: 2, cpu: 2, memory_mb: 4096, enabled: true, env: {}, forwards: [], volumes: [],
  },
].map(serverTemplate);

/* An editor of an empty lab with what save() reads, the DOM parts stubbed. */
function editor() {
  const ed = Object.create(Editor.prototype);
  const element = () => ({ hidden: true, disabled: false, classList: { toggle: () => {} } });
  Object.assign(ed, {
    model: new StudioModel({ expected_version: 0, lab: {}, nodes: [], links: [], layout: {} }, TEMPLATES, { router: 'r' }),
    config: { can_write: true, urls: { save: '/save' } },
    locked: false,
    forwardsOnly: false,
    dirty: false,
    changes: 0,
    saving: false,
    keepDraft: false,
    validation: 0,
    validated: 0,
    el: { dirty: element(), save: element(), start: null, apply: null },
    panel: { packsSaved: () => {} },
  });
  ed.showDraftNotice = () => {};
  ed.showIssues = () => {};
  ed.clearDraft = () => {};
  ed.writeDraft = () => {};
  ed.scheduleValidate = () => { ed.validated += 1; };
  return ed;
}

/* A fetch whose answer the test releases: resolves with a JSON 200 save answer. */
function pendingFetch() {
  let release;
  const gate = new Promise((resolve) => { release = resolve; });
  globalThis.fetch = async () => {
    const data = await gate;
    return {
      ok: true, status: 200, type: 'basic',
      headers: { get: () => 'application/json' },
      json: async () => data,
    };
  };
  return release;
}

test('a save with no edit during the PUT clears the unsaved state', async () => {
  const ed = editor();
  ed.model.addNode('srl', { x: 0, y: 0 });
  ed.setDirty(true);
  const release = pendingFetch();
  const saving = ed.save();
  release({ topology_version: 1, ids: {}, errors: [], warnings: [] });
  assert.equal(await saving, true);
  assert.equal(ed.dirty, false);
  assert.equal(ed.el.dirty.hidden, true, 'no "unsaved" chip');
});

test('an edit made while the save is on its way stays unsaved', async () => {
  const ed = editor();
  const first = ed.model.addNode('srl', { x: 0, y: 0 });
  ed.setDirty(true);
  const release = pendingFetch();
  const saving = ed.save();
  // The canvas stays editable during the PUT.
  ed.model.addNode('srl', { x: 100, y: 0 });
  ed.setDirty(true);
  release({ topology_version: 1, ids: { [first.id]: 41 }, errors: [], warnings: [] });
  assert.equal(await saving, true);
  assert.equal(ed.dirty, true, 'the leave-page warning still applies');
  assert.equal(ed.el.dirty.hidden, false, 'the "unsaved" chip stays');
  assert.equal(ed.validated, 1, 'the edit is validated again');
  assert.equal(first.id, 41);
});

/* A fetch answering the save PUT, then map-state.json with `busy`. */
function routedFetch(busy) {
  const calls = [];
  globalThis.fetch = async (url, options = {}) => {
    calls.push(`${options.method || 'GET'} ${url}`);
    const data = url === '/state' ? { lab: { busy } } : { topology_version: 1, ids: {}, errors: [], warnings: [] };
    return { ok: true, status: 200, type: 'basic', headers: { get: () => 'application/json' }, json: async () => data };
  };
  return calls;
}

function startable() {
  const ed = editor();
  ed.config.urls.state = '/state';
  ed.config.urls.start = '/start';
  ed.el.start = { disabled: false, dataset: {}, removeAttribute: () => {} };
  ed.panel.issues = { errors: [] };
  ed.opened = [];
  ed.toasts = [];
  globalThis.window = {
    htmx: { ajax: async (method, url) => { ed.opened.push(url); } },
    NetStudio: { toast: (message, status) => ed.toasts.push([message, status]) },
  };
  ed.model.addNode('srl', { x: 0, y: 0 });
  ed.setDirty(true);
  return ed;
}

test('start after a save that queued an operation: says so, no start dialog', async () => {
  const ed = startable();
  const calls = routedFetch(true);
  await ed.start();
  assert.deepEqual(calls, ['PUT /save', 'GET /state']);
  assert.deepEqual(ed.opened, [], 'the start would be refused as busy');
  assert.equal(ed.toasts.at(-1)[1], 'error');
  assert.match(ed.toasts.at(-1)[0], /operation is in progress on this lab/);
  assert.equal(ed.starting, false);
});

test('start with no operation running opens the start dialog', async () => {
  const ed = startable();
  routedFetch(false);
  await ed.start();
  assert.deepEqual(ed.opened, ['/start']);
});

/* An editor with a stub map that counts its fits, for the follow of the nodes added. */
function canvasEditor() {
  const ed = editor();
  const fits = [];
  ed.map = {
    fits,
    preview: null,
    fitToView: (options) => { fits.push(options); },
    addDevice: () => {},
    addLink: () => {},
    removeDevice: () => {},
    updateDevice: () => {},
    getPositions: () => ({}),
    getLinkPreview: () => ed.map.preview,
    select: () => {},
    hitTest: () => null,
  };
  ed.panel.render = () => {};
  ed.config.mgmt = { subnet: '' };
  ed.showMgmt = false;
  ed.drawnNames = new Map();
  ed.selection = { nodes: new Set(), links: new Set() };
  ed.follow = true;
  ed.panning = false;
  return ed;
}

/* A pointer press on the drawing (`svg`) or elsewhere on the canvas. */
function press(ed, onDrawing = true) {
  ed.pressed({ clientX: 10, clientY: 10, target: { closest: (sel) => (sel === 'svg' && onDrawing ? {} : null) } });
}

test('the view fits after each node added while the user has not zoomed or panned', () => {
  const ed = canvasEditor();
  ed.freeCenter = () => ({ point: { x: 0, y: 0 }, visible: true });
  ed.addAtCenter('srl');
  ed.addAtCenter('srl');
  assert.equal(ed.map.fits.length, 2);
  assert.equal(ed.map.fits[0], undefined, 'the default fit: animated, with the zoom cap of NetStudioFit');
  ed.clipboard = ed.model.copyNodes([...ed.model.nodes.keys()]);
  ed.paste();
  assert.equal(ed.map.fits.length, 3, 'a paste fits too');
});

test('a pan by hand stops the follow; a + that lands out of view still fits', () => {
  const ed = canvasEditor();
  press(ed); // on the background
  ed.zoomed({ scale: 1, center: { x: 5, y: 0 } });
  ed.panning = false; // pointer up
  assert.equal(ed.follow, false);
  ed.freeCenter = () => ({ point: { x: 0, y: 0 }, visible: true });
  ed.addAtCenter('srl');
  assert.equal(ed.map.fits.length, 0, 'no fit after a pan by hand');
  ed.freeCenter = () => ({ point: { x: 900, y: 0 }, visible: false });
  ed.addAtCenter('srl');
  assert.equal(ed.map.fits.length, 1, 'shown when the view has no free room left');
});

test('a node drag, a press outside the drawing or a fit is not a pan by hand', () => {
  const ed = canvasEditor();
  ed.map.hitTest = () => ({ type: 'device', id: 'x' });
  press(ed);
  ed.zoomed({ scale: 1, center: { x: 0, y: 0 } });
  assert.equal(ed.follow, true, 'a press on a node drags it');
  ed.map.hitTest = () => null;
  press(ed, false);
  ed.zoomed({ scale: 1, center: { x: 0, y: 0 } });
  assert.equal(ed.follow, true, 'a press on the controls or a box over the canvas');
  ed.panning = false;
  ed.zoomed({ scale: 2, center: { x: 0, y: 0 } });
  assert.equal(ed.follow, true, 'a zoom with nothing pressed: a fit');
});

test('a zoom or a pan keeps the view of NetMap as the layout saved', () => {
  // NetMap's view:zoom payload is {scale, center: {x, y}}, center being the translation.
  const ed = canvasEditor();
  ed.zoomed({ scale: 1.5, center: { x: -120, y: 40 } });
  assert.deepEqual(JSON.parse(JSON.stringify(ed.model.layout)), { zoom: 1.5, pan: { x: -120, y: 40 } });
  ed.locked = true;
  ed.zoomed({ scale: 2, center: { x: 0, y: 0 } });
  assert.equal(ed.model.layout.zoom, 1.5, 'a locked studio keeps its stored layout');
});

/* An editor of two nodes with a stub NetMap link preview, for the link creation. */
function linkEditor() {
  const ed = canvasEditor();
  const classes = new Set();
  ed.el.canvas = { classList: { add: (...c) => c.forEach((x) => classes.add(x)), remove: (...c) => c.forEach((x) => classes.delete(x)), contains: (c) => classes.has(c) } };
  ed.el.hint = { textContent: '', hidden: true };
  Object.assign(ed.map, {
    links: [],
    startLinkPreview: (from) => { ed.map.preview = { from }; },
    stopLinkPreview: () => { ed.map.preview = null; },
    addLink: (l) => ed.map.links.push(l),
  });
  ed.toasts = [];
  globalThis.window = { NetStudio: { toast: (message, status) => ed.toasts.push([message, status]) } };
  const a = ed.model.addNode('srl', { x: 0, y: 0 });
  const b = ed.model.addNode('srl', { x: 100, y: 0 });
  return { ed, a: a.uid, b: b.uid };
}

const SHIFT = { shiftKey: true };

test('Shift + click on a node starts a link, a click on another node ends it', () => {
  const { ed, a, b } = linkEditor();
  ed.nodeClick(a, SHIFT);
  assert.deepEqual(ed.map.preview, { from: a });
  assert.equal(ed.el.hint.hidden, false, 'the hint of the link in progress');
  assert.ok(ed.el.canvas.classList.contains('is-linking'));
  ed.nodeClick(b, {});
  assert.equal(ed.model.links.size, 1);
  const link = [...ed.model.links.values()][0];
  assert.equal(link.a, a);
  assert.equal(link.b, b);
  assert.equal(ed.map.preview, null, 'one link, then back to normal: no mode');
  assert.equal(ed.el.hint.hidden, true);
  assert.ok(!ed.el.canvas.classList.contains('is-linking'));
  assert.deepEqual([...ed.selection.links], [link.uid], 'the new link is selected');
  assert.equal(ed.dirty, true);
});

test('Esc, a click on the canvas or on the source again cancels the link', () => {
  const { ed, a } = linkEditor();
  ed.nodeClick(a, SHIFT);
  assert.equal(ed.cancelLink(), true);
  assert.equal(ed.map.preview, null);
  assert.equal(ed.cancelLink(), false, 'nothing left to cancel');
  ed.nodeClick(a, SHIFT);
  ed.nodeClick(a, {});
  assert.equal(ed.map.preview, null);
  assert.equal(ed.model.links.size, 0);
  assert.match(ed.toasts.at(-1)[0], /cannot be linked to itself/);
});

test('Shift + click with other nodes selected extends the selection', () => {
  const { ed, a, b } = linkEditor();
  ed.nodeClick(a, {});
  ed.nodeClick(b, SHIFT);
  assert.equal(ed.map.preview, null, 'no link started');
  assert.deepEqual([...ed.selection.nodes].sort(), [a, b].sort());
  ed.nodeClick(a, { ctrlKey: true });
  assert.deepEqual([...ed.selection.nodes], [b], 'Ctrl + click takes it out');
  ed.nodeClick(b, SHIFT);
  assert.deepEqual(ed.map.preview, { from: b }, 'only this node selected: Shift + click starts a link');
});

test('the right-click menu offers Create link, which starts the same link', () => {
  const { ed, a } = linkEditor();
  const menu = ed.deviceMenu({ id: a });
  assert.deepEqual(menu.map((i) => i.id || i.label), ['r1', 'create-link']);
  assert.equal(ed.deviceMenu({ id: 'mgmt' }), null, 'the management network is not a node');
  assert.equal(ed.startLink(a), true);
  assert.deepEqual(ed.map.preview, { from: a });
});

test('a locked studio or read access creates no link', () => {
  const { ed, a } = linkEditor();
  ed.locked = true;
  assert.equal(ed.deviceMenu({ id: a }), null);
  ed.nodeClick(a, SHIFT);
  assert.equal(ed.map.preview, null);
  assert.deepEqual([...ed.selection.nodes], [a], 'Shift + click still selects');
  ed.locked = false;
  ed.config.can_write = false;
  assert.equal(ed.startLink(a), false);
});

test('a refused link keeps the link in progress and says why', () => {
  const { ed, a, b } = linkEditor();
  ed.nodeClick(a, SHIFT);
  ed.nodeClick(b, {});
  ed.nodeClick(a, SHIFT);
  ed.nodeClick(b, {}); // the srl template has 2 interfaces: a second link a-b is fine
  ed.nodeClick(a, SHIFT);
  ed.nodeClick(b, {}); // no free interface left
  assert.equal(ed.model.links.size, 2);
  assert.deepEqual(ed.map.preview, { from: a });
  assert.equal(ed.toasts.at(-1)[1], 'error');
});
