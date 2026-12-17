// Unit tests of the studio inspector (static/js/studio/panel.js), run by `make js-test` with
// `node --test`: how the "Boots with" choices of the server are shown (startupOptions). The
// choices, their labels and what the validation box says about a start are the server's
// (apps/labs/tests/test_studio_lists.py, test_studio_summary.py).
import { test } from 'node:test';
import assert from 'node:assert/strict';

import { Panel } from '../../static/js/studio/panel.js';

test('"Boots with": the choices of the server, the node value kept when they lack it', () => {
  const stored = {
    options: [{ value: 'latest', label: 'Latest saved version (v1)' }, { value: 'version:9', label: 'v1, saved 2026-11-02' },
      { value: 'template', label: 'Template default' }],
    help: null, fixed: false,
  };
  const panel = { config: { startup: { 5: stored } } };
  const node = { id: 5, startup_choice: 'latest', startup_version: null };
  const router = Panel.prototype.startupOptions.call(panel, node, { startup: { options: [], help: 'x', fixed: false } });
  assert.deepEqual(router.options.map(([value]) => value), ['latest', 'version:9', 'template']);
  assert.equal(router.options[0][1], 'Latest saved version (v1)');
  // A version no longer saved stays offered, before the template default.
  const gone = Panel.prototype.startupOptions.call(panel, { ...node, startup_choice: 'version', startup_version: 3 }, null);
  assert.deepEqual(gone.options.map(([value]) => value), ['latest', 'version:9', 'version:3', 'template']);
  // A new node takes the choices of its template; an app shows its own value, fixed.
  const app = { startup: { options: [{ value: 'latest', label: 'Template default' }], help: 'Apps keep no saved configuration.', fixed: true } };
  const fixed = Panel.prototype.startupOptions.call(panel, { id: 'new-1', startup_choice: 'template', startup_version: null }, app);
  assert.equal(fixed.fixed, true);
  assert.deepEqual(fixed.options, [['template', 'Template default']]);
});

test('A management service ticked forwards its port, unticked removes the rule', () => {
  const sv = { service: 'gnmi', label: 'gNMI', port: 6030, protocol: 'tcp', default_on: false };
  const node = { template: 'ceos', forwards: [{ id: 7, node_port: 22, protocol: 'tcp', description: 'SSH' }] };
  const added = [];
  const removed = [];
  const toasts = [];
  const panel = {
    locked: false,
    forwardsOnly: false,
    current: () => 'n1',
    model: {
      node: () => node,
      template: () => ({ services: [{ service: 'ssh', label: 'SSH', port: 22, protocol: 'tcp' }, sv] }),
      addForward: (uid, value, pending) => {
        added.push({ uid, value, pending });
        const rule = { id: 'c1', ...value };
        node.forwards.push(rule);
        return rule;
      },
    },
    edit: (fn) => fn(),
    hooks: { toast: (text) => toasts.push(text) },
    removeForward: (uid, id) => {
      removed.push([uid, id]);
      node.forwards = node.forwards.filter((f) => String(f.id) !== id);
    },
  };
  Panel.prototype.toggleService.call(panel, 'gnmi', true);
  assert.deepEqual(added, [{ uid: 'n1', value: { node_port: 6030, protocol: 'tcp', description: 'gNMI' }, pending: false }]);
  assert.match(toasts[0], /gNMI forwarded/);
  // Ticked again while the rule is there: nothing more.
  Panel.prototype.toggleService.call(panel, 'gnmi', true);
  assert.equal(added.length, 1);
  Panel.prototype.toggleService.call(panel, 'ssh', false);
  assert.deepEqual(removed, [['n1', '7']]);
  // A deployed lab: the rule is added as pending; a read-only studio changes nothing.
  Panel.prototype.toggleService.call({ ...panel, locked: true, forwardsOnly: true }, 'ssh', true);
  assert.equal(added.at(-1).pending, true);
  const before = added.length;
  Panel.prototype.toggleService.call({ ...panel, locked: true, forwardsOnly: false }, 'restconf', true);
  assert.equal(added.length, before);
});

test('ticking a service again takes back its removal instead of adding a second rule', () => {
  const node = { forwards: [{ id: 7, node_port: 22, protocol: 'tcp', status: 'pending_remove', removed: true, restorable: true }] };
  const restored = [];
  const added = [];
  const toasts = [];
  const panel = {
    locked: true,
    forwardsOnly: true,
    current: () => 'n1',
    model: {
      node: () => node,
      template: () => ({ services: [{ service: 'ssh', label: 'SSH', port: 22, protocol: 'tcp' }] }),
      addForward: (uid, value) => { added.push(value); return { id: 'c1', ...value }; },
      restoreForward: (uid, id) => { restored.push(id); return true; },
    },
    edit: (fn) => fn(),
    render: () => {},
    hooks: { toast: (text) => toasts.push(text) },
  };
  Panel.prototype.toggleService.call(panel, 'ssh', true);
  assert.deepEqual([restored, added], [['7'], []]);
  assert.match(toasts[0], /removal of 22\/tcp is cancelled/);
  // A removal already saved: no second rule, the user is told when it applies.
  node.forwards[0].restorable = false;
  Panel.prototype.toggleService.call(panel, 'ssh', true);
  assert.deepEqual([restored.length, added.length], [1, 0]);
  assert.match(toasts[1], /saved: it applies at the next start/);
});

/* A minimal document for `el`: elements keep their tag, attributes, text and children. */
function fakeDocument() {
  const make = (tag) => ({
    tag, attrs: {}, children: [], className: '', textContent: '',
    classList: { add() {} },
    setAttribute(key, value) { this.attrs[key] = value; },
    append(child) { this.children.push(child); },
  });
  return { createElement: make, createTextNode: (text) => ({ tag: '#text', textContent: text }) };
}

test('a node whose template has no image: the message, and the Images page for an administrator', () => {
  const saved = globalThis.document;
  globalThis.document = fakeDocument();
  try {
    const issue = { field: 'image_reference', code: 'image_none', message: 'The template Arista cEOS has no image: upload one or pull it from your registry, then choose it here.' };
    const own = [['error', issue]];
    const input = { value: '', classList: { add() {} } };
    const admin = { config: { can_pull: true, urls: { images: '/images/' } }, hooks: {} };
    const box = Panel.prototype.feedback.call(admin, own, 'image_reference', input);
    assert.equal(box.children[0].textContent, issue.message);
    const link = box.children.find((child) => child.tag === 'a');
    assert.equal(link.attrs.href, '/images/');
    assert.equal(link.textContent, 'Open the Images page');
    // A lab user gets no link: the server sends no Images URL.
    const user = { config: { can_pull: false, urls: { images: '' } }, hooks: {} };
    const plain = Panel.prototype.feedback.call(user, own, 'image_reference', input);
    assert.equal(plain.children.find((child) => child.tag === 'a'), undefined);
  } finally {
    globalThis.document = saved;
  }
});

test('a node without an image starts on "Choose an image", then the library the server lists', () => {
  const panel = { overview: null };
  const t = { image_choices: ['ceos:4.35.3F', 'srl:1'] };
  assert.deepEqual(Panel.prototype.imageOptions.call(panel, { id: 'new-1', image_reference: '' }, t), ['', 'ceos:4.35.3F', 'srl:1']);
  assert.deepEqual(Panel.prototype.imageOptions.call(panel, { id: 'new-1', image_reference: 'ceos:4.35.3F' }, t), ['ceos:4.35.3F', 'srl:1']);
});

test('the Packs group comes from the server: an instance asks by id, one not saved by stack', () => {
  // Outside a page there is no #st-packs-park: no group, nothing drawn in JavaScript.
  const asked = [];
  const panel = { packsBox: (key, query) => { asked.push([key, query]); return null; } };
  assert.equal(Panel.prototype.instancePacks.call(panel, { id: 5, stack: 'tool' }), null);
  Panel.prototype.instancePacks.call(panel, { id: 'new-2', stack: 'net box' });
  assert.deepEqual(asked, [['instance-5', 'instance=5'], ['stack-net box', 'stack=net%20box']]);
  assert.equal(Panel.prototype.packsBox.call({ config: { urls: { packs: '/x' } } }, 'lab'), null);
});
