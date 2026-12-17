// Unit tests of undo and redo in the studio (static/js/studio/history.js and the Editor
// methods that use it), run by `make js-test` with `node --test`.
import { test } from 'node:test';
import assert from 'node:assert/strict';

import { History } from '../../static/js/studio/history.js';
import { Editor } from '../../static/js/studio/editor.js';
import { StudioModel } from '../../static/js/studio/model.js';
import { serverTemplate } from './studio-fixtures.mjs';

globalThis.window = {};
globalThis.document = { cookie: '', body: { getAttribute: () => null, setAttribute: () => {} } };

test('undo goes back one step, redo forward, a new edit drops the steps undone', () => {
  const h = new History();
  h.reset('s0');
  h.record('s1', 'add r1');
  h.record('s2', 'add r2');
  assert.equal(h.undoLabel, 'add r2');
  assert.equal(h.undo().state, 's1');
  assert.equal(h.current, 's1');
  assert.equal(h.redoLabel, 'add r2');
  assert.equal(h.redo().state, 's2');
  h.undo();
  h.record('s3', 'delete r1');
  assert.equal(h.canRedo, false, 'the step undone is gone');
  assert.equal(h.undo().state, 's1');
  assert.equal(h.undo().state, 's0');
  assert.equal(h.undo(), null, 'nothing before the start');
});

test('atSaved: only the saved state, never a draft put back', () => {
  const h = new History();
  h.reset('saved');
  assert.equal(h.atSaved, true);
  h.record('s1', 'add r1');
  assert.equal(h.atSaved, false);
  h.undo();
  assert.equal(h.atSaved, true, 'undone back to the saved topology');
  const draft = new History();
  draft.reset('draft', { saved: false });
  draft.record('s1', 'add r1');
  draft.undo();
  assert.equal(draft.atSaved, false);
});

test('the history keeps `limit` steps; the saved state dropped is out of reach', () => {
  const h = new History(2);
  h.reset('s0');
  h.record('s1', 'a');
  h.record('s2', 'b');
  h.record('s3', 'c');
  assert.equal(h.undo().state, 's2');
  assert.equal(h.undo().state, 's1');
  assert.equal(h.undo(), null);
  assert.equal(h.atSaved, false, 's0 (saved) was dropped');
});

const TEMPLATES = [
  {
    slug: 'srl', name: 'SRL', category: 'router', vendor: 'Nokia', kind: 'nokia_srlinux',
    netmap_type: 'router', default_image: 'ghcr.io/nokia/srlinux:25.7.1', if_pattern: 'e1-{n}',
    if_max: 2, cpu: 2, memory_mb: 4096, enabled: true, env: {}, forwards: [], volumes: [],
  },
].map(serverTemplate);

/* An editor of an empty lab with a history, the canvas and the DOM stubbed. */
function editor() {
  const ed = Object.create(Editor.prototype);
  const element = () => ({ hidden: true, disabled: false, title: '', classList: { toggle: () => {} }, setAttribute() {} });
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
    selection: { nodes: new Set(), links: new Set(), stacks: new Set() },
    el: { dirty: element(), save: element(), start: null, apply: null, undo: element(), redo: element() },
    panel: { packsSaved: () => {} },
    map: { load: () => {}, getLinkPreview: () => null },
    toasts: [],
  });
  ed.history = new History();
  ed.history.reset(ed.model.snapshot());
  ed.showDraftNotice = () => {};
  ed.clearDraft = () => {};
  ed.writeDraft = () => {};
  ed.scheduleValidate = () => {};
  ed.redraw = () => {};
  ed.select = (nodes = []) => { ed.selected = nodes; };
  globalThis.window = { NetStudio: { toast: (message) => ed.toasts.push(message) } };
  return ed;
}

test('undo takes an added node away and clears "Unsaved changes"; redo puts it back', () => {
  const ed = editor();
  const node = ed.model.addNode('srl', { x: 0, y: 0 });
  ed.setDirty(true, `add ${node.name}`);
  assert.equal(ed.el.undo.disabled, false);
  assert.equal(ed.el.undo.title, 'Undo: add r1 (Ctrl+Z)');
  assert.equal(ed.undo(), true);
  assert.equal(ed.model.nodes.size, 0);
  assert.equal(ed.dirty, false, 'the saved topology is back');
  assert.equal(ed.el.undo.disabled, true);
  assert.deepEqual(ed.toasts, ['Undone: add r1.']);
  assert.equal(ed.redo(), true);
  assert.equal(ed.model.node(node.uid).name, 'r1');
  assert.equal(ed.dirty, true);
});

test('the selection keeps only what is still there after an undo', () => {
  const ed = editor();
  const r1 = ed.model.addNode('srl', { x: 0, y: 0 });
  ed.setDirty(true, 'add r1');
  const r2 = ed.model.addNode('srl', { x: 100, y: 0 });
  ed.setDirty(true, 'add r2');
  ed.selection.nodes = new Set([r1.uid, r2.uid]);
  ed.undo();
  assert.deepEqual(ed.selected, [r1.uid]);
});

test('an edit without a step (a draft put back) does not add one', () => {
  const ed = editor();
  ed.model.addNode('srl', { x: 0, y: 0 });
  ed.setDirty(true, null);
  assert.equal(ed.history.canUndo, false);
});

test('a save starts a new history: nothing to undo across it', async () => {
  const ed = editor();
  ed.showIssues = () => {};
  ed.model.addNode('srl', { x: 0, y: 0 });
  ed.setDirty(true, 'add r1');
  globalThis.fetch = async () => ({
    ok: true, status: 200, type: 'basic', headers: { get: () => 'application/json' },
    json: async () => ({ topology_version: 1, ids: {}, errors: [], warnings: [] }),
  });
  assert.equal(await ed.save(), true);
  assert.equal(ed.history.canUndo, false);
  assert.equal(ed.el.undo.disabled, true);
  assert.equal(ed.undo(), false);
});

test('a viewer has no undo', () => {
  const ed = editor();
  ed.model.addNode('srl', { x: 0, y: 0 });
  ed.setDirty(true, 'add r1');
  ed.config.can_write = false;
  assert.equal(ed.undo(), false);
  assert.equal(ed.model.nodes.size, 1);
});
