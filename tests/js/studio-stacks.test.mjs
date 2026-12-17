// Unit tests of the stacks in the studio: the model drop, names,
// groups, payload and save answer, and the editor drop and delete on stub NetMap and DOM. Run
// by `make js-test` with `node --test`.
import { test } from 'node:test';
import assert from 'node:assert/strict';

import { Editor } from '../../static/js/studio/editor.js';
import { StudioError, StudioModel, groupId } from '../../static/js/studio/model.js';
import { serverTemplate } from './studio-fixtures.mjs';

globalThis.window = {};
globalThis.document = { cookie: '', body: { getAttribute: () => null, setAttribute: () => {} } };

const TEMPLATES = [
  {
    slug: 'linux', name: 'Linux host', category: 'app', vendor: 'Generic', kind: 'linux',
    netmap_type: 'server', default_image: 'alpine:3', if_pattern: 'eth{n}', if_max: 4,
    cpu: 0.5, memory_mb: 512, enabled: true, env: {}, forwards: [], volumes: [],
  },
  {
    slug: 'srl', name: 'SRL', category: 'router', vendor: 'Nokia', kind: 'nokia_srlinux',
    netmap_type: 'router', default_image: 'srl:1', if_pattern: 'e1-{n}', if_max: 2, cpu: 2,
    memory_mb: 4096, enabled: true, env: {}, forwards: [], volumes: [],
  },
].map(serverTemplate);

const COLLECTOR = {
  slug: 'prelude-collector', name: 'Prelude Collector', logo: 'prelude', logo_url: '/static/x.svg',
  enabled: true, instance_name: 'collector', web: 'collector', login: 'admin / pw',
  members: [
    {
      key: 'collector', netmap_type: 'server', vendor: 'Generic',
      node: {
        template: 'linux', image_reference: 'collector:1', cpu: 2, memory_mb: 2048,
        env: { DB_HOST: '${node:db}', DB_PASSWORD: '${secret:db_password}' }, exec: [],
        entrypoint: '', cmd: '', advanced: {}, mgmt_on: true, wait_for: ['db'],
        forwards: [{ port: 4030, protocol: 'tcp', description: 'HTTPS' }],
        volumes: [{ name: 'data', path: '/app/storage' }], files: [{ name: 'a.yml', path: '/etc/a.yml', content: 'x' }],
      },
    },
    {
      key: 'db', netmap_type: 'server', vendor: 'Generic',
      node: {
        template: 'linux', image_reference: 'postgres:18-alpine', cpu: 1, memory_mb: 1024,
        env: { POSTGRES_PASSWORD: '${secret:db_password}' }, exec: [], entrypoint: '', cmd: '',
        advanced: { healthcheck: { test: ['CMD-SHELL', 'pg_isready'] } }, mgmt_on: true,
        wait_for: [], forwards: [], volumes: [{ name: 'pgdata', path: '/var/lib/postgresql' }], files: [],
      },
    },
  ],
};

function model(payload = { expected_version: 0, lab: {}, nodes: [], links: [], layout: {} }, stacks = [COLLECTOR]) {
  return new StudioModel(payload, TEMPLATES, { router: 'r', app: 'app' }, stacks);
}

test('dropping a stack adds the instance and its members, named after it', () => {
  const m = model();
  const { instance, nodes } = m.addStack('prelude-collector', { x: 100, y: 100 });
  assert.equal(instance.name, 'collector1');
  assert.deepEqual(nodes.map((n) => n.name), ['collector1', 'collector1-db']);
  assert.deepEqual(nodes.map((n) => n.stack_member), ['collector', 'db']);
  assert.ok(nodes.every((n) => n.stack === instance.id));
  const [collector, db] = nodes;
  assert.equal(collector.env.DB_HOST, '${node:db}', 'placeholders stay until the start');
  assert.deepEqual(collector.stages, { create: { 'wait-for': [{ node: 'collector1-db', stage: 'healthy' }] } });
  assert.deepEqual(db.stages, {});
  assert.equal(collector.forwards[0].node_port, 4030);
  assert.equal(collector.forwards[0].host_port, null);
  assert.equal(collector.files[0].path, '/etc/a.yml');
  assert.notEqual(collector.x, db.x, 'members are spread around the drop point');
});

test('a second drop takes the next free instance name', () => {
  const m = model();
  m.addStack('prelude-collector', { x: 0, y: 0 });
  m.addNode('linux', { x: 400, y: 0 }); // app1
  m.nodes.get([...m.nodes.keys()].pop()).name = 'collector2-db';
  const { instance } = m.addStack('prelude-collector', { x: 0, y: 300 });
  assert.equal(instance.name, 'collector3', 'collector2 would clash with an existing node name');
});

test('members are not copied alone', () => {
  // A member renamed or linked alone is the server's (stacks member_renamed, stack_member_link).
  const m = model();
  const { nodes } = m.addStack('prelude-collector', { x: 0, y: 0 });
  const router = m.addNode('srl', { x: 300, y: 0 });
  assert.deepEqual(m.copyNodes([nodes[0].uid, router.uid]).nodes.map((n) => n.name), ['r1']);
  assert.equal(m.setNodeField(nodes[1].uid, 'cpu', '2'), true, 'other settings change');
});

test('the payload lists the instance and the members carry it', () => {
  const m = model();
  const { instance } = m.addStack('prelude-collector', { x: 0, y: 0 });
  const payload = m.toPayload();
  assert.deepEqual(payload.stacks, [{ id: instance.id, stack: 'prelude-collector', name: 'collector1' }]);
  assert.deepEqual(payload.nodes.map((n) => [n.stack, n.stack_member]), [[instance.id, 'collector'], [instance.id, 'db']]);
});

test('the save answer gives the instance and its members their row ids', () => {
  const m = model();
  const { instance, nodes } = m.addStack('prelude-collector', { x: 0, y: 0 });
  m.applySave({ topology_version: 1, ids: { [instance.id]: 9, [nodes[0].id]: 41, [nodes[1].id]: 42 } });
  assert.equal(m.instance(instance.uid).id, 9);
  assert.deepEqual(m.membersOf(instance.uid).map((n) => n.stack), [9, 9]);
  assert.deepEqual(m.toPayload().stacks[0], { id: 9, stack: 'prelude-collector', name: 'collector1' });
});

test('a stored instance is read back with its members, as one collapsed group', () => {
  const node = (id, name, member) => ({
    id, name, template: 'linux', image_reference: 'x', cpu: 1, memory_mb: 512, env: {}, x: 0, y: 0,
    forwards: [], volumes: [], stack: 5, stack_member: member,
  });
  const m = model({
    expected_version: 3, lab: {}, links: [], layout: {},
    nodes: [node(41, 'collector1', 'collector'), node(42, 'collector1-db', 'db')],
    stacks: [{ id: 5, stack: 'prelude-collector', name: 'collector1', stack_name: 'Prelude Collector' }],
  });
  const [group] = m.mapData().groups;
  assert.deepEqual(group, {
    id: groupId('5'), name: 'collector1', devices: ['41', '42'], collapsible: true, collapsed: true,
    highlighted: true, icon: 'stack-prelude',
  });
  m.expanded.add('5');
  assert.equal(m.mapData().groups[0].collapsed, false);
  assert.equal(m.removeStack('5').length, 2);
  assert.equal(m.nodes.size, 0);
  assert.equal(m.toPayload().stacks.length, 0);
});

test('a disabled or unknown stack cannot be dropped', () => {
  const m = new StudioModel({ nodes: [], links: [] }, TEMPLATES, {}, [{ ...COLLECTOR, enabled: false }]);
  assert.throws(() => m.addStack('prelude-collector', { x: 0, y: 0 }), StudioError);
  assert.throws(() => m.addStack('nope', { x: 0, y: 0 }), StudioError);
});

/* An editor on a stub NetMap: what the stack drop and delete call. */
function editor() {
  const calls = [];
  const map = {
    load: (data) => calls.push(['load', data]),
    addDevice: () => {}, removeDevice: () => {}, addLink: () => {}, removeLink: () => {},
    updateDevice: () => {}, updateLink: () => {}, select: () => {}, getLinkPreview: () => null,
    getPositions: () => ({}), expandGroup: (id) => calls.push(['expand', id]),
    collapseGroup: (id) => calls.push(['collapse', id]), isGroupCollapsed: () => true,
  };
  const ed = Object.create(Editor.prototype);
  const element = () => ({ hidden: true, disabled: false, classList: { toggle: () => {} } });
  Object.assign(ed, {
    model: model(), map, calls, config: { can_write: true, host: { name: 'h1' }, mgmt: {} }, locked: false,
    showMgmt: false, dirty: false, changes: 0, keepDraft: false, saving: false,
    selection: { nodes: new Set(), links: new Set(), stacks: new Set() },
    drawnStatus: new Map(), drawnNames: new Map(),
    el: { dirty: element(), save: element(), start: null, apply: null },
    panel: { render: () => {}, issues: { errors: [], warnings: [] } },
    toasts: [],
  });
  ed.scheduleValidate = () => {};
  ed.writeDraft = () => {};
  ed.clearDraft = () => {};
  return ed;
}

test('the editor drop draws the instance as a group and selects it', () => {
  const ed = editor();
  const added = ed.addStack('prelude-collector', { x: 104, y: 98 });
  assert.equal(added.instance.name, 'collector1');
  const load = ed.calls.find(([kind]) => kind === 'load');
  assert.ok(load, 'NetMap takes groups at load: the topology is drawn again');
  assert.equal(load[1].groups.length, 1);
  assert.deepEqual([...ed.selection.stacks], [added.instance.uid]);
  assert.equal(ed.dirty, true);
});

test('a click on a collapsed group selects the instance; a member choice expands it', () => {
  const ed = editor();
  const { instance, nodes } = ed.addStack('prelude-collector', { x: 0, y: 0 });
  ed.select();
  ed.groupClick({ id: groupId(instance.uid) });
  assert.deepEqual([...ed.selection.stacks], [instance.uid]);
  ed.select([nodes[1].uid]);
  assert.ok(ed.calls.some(([kind, id]) => kind === 'expand' && id === groupId(instance.uid)));
  assert.ok(ed.model.expanded.has(instance.uid));
});

test('the + of a collapsed group expands the instance instead of selecting it', () => {
  const ed = editor();
  const { instance } = ed.addStack('prelude-collector', { x: 0, y: 0 });
  ed.select();
  ed.calls.length = 0;
  const plus = { target: { closest: (selector) => (selector === '.netmap-group-expand' ? {} : null) } };
  ed.groupClick({ id: groupId(instance.uid) }, plus);
  assert.ok(ed.calls.some(([kind, id]) => kind === 'expand' && id === groupId(instance.uid)));
  assert.ok(ed.model.expanded.has(instance.uid));
  assert.deepEqual([...ed.selection.stacks], [], 'the instance is not selected');
});

test('a member is drawn with the icon the server gives it, unless the node has its own', () => {
  const stacks = [{ ...COLLECTOR, members: COLLECTOR.members.map((m) => (m.key === 'db' ? { ...m, netmap_type: 'stack-database' } : m)) }];
  const m = model(undefined, stacks);
  const { nodes } = m.addStack('prelude-collector', { x: 0, y: 0 });
  const types = Object.fromEntries(nodes.map((n) => [n.stack_member, m.device(n).type]));
  assert.equal(types.db, 'stack-database');
  assert.equal(types.collector, 'server');
  nodes[1].icon = 'router';
  assert.equal(m.device(nodes[1]).type, 'router');
});

test('a member shows the vendor the server gives it (the stack vendor for the web member)', () => {
  const m = model(undefined, [{ ...COLLECTOR, members: COLLECTOR.members.map((x) => (x.key === 'collector' ? { ...x, vendor: 'Arolo' } : x)) }]);
  const { nodes } = m.addStack('prelude-collector', { x: 0, y: 0 });
  const vendors = Object.fromEntries(nodes.map((n) => [n.stack_member, m.device(n).vendor]));
  assert.equal(vendors.collector, 'Arolo');
  assert.notEqual(vendors.db, 'Arolo');
});

test('deleting the instance deletes every member, after confirmation', () => {
  const ed = editor();
  const { instance } = ed.addStack('prelude-collector', { x: 0, y: 0 });
  let asked = null;
  ed.confirm = (question) => { asked = question; };
  ed.askDelete();
  assert.match(asked.title, /collector1/);
  assert.match(asked.text, /collector1-db/);
  asked.ok();
  assert.equal(ed.model.nodes.size, 0);
  assert.equal(ed.model.instance(instance.uid), null);
});

test('dragging a collapsed instance moves its members in the model', () => {
  const ed = editor();
  const { instance, nodes } = ed.addStack('prelude-collector', { x: 0, y: 0 });
  ed.setDirty(false);
  ed.map.getPositions = () => ({ [nodes[0].uid]: { x: 300.4, y: 200 }, [nodes[1].uid]: { x: 380, y: 200 } });
  ed.drawMgmt = () => {};
  ed.groupMoved({ id: groupId(instance.uid) });
  assert.deepEqual(ed.model.membersOf(instance.uid).map((n) => [n.x, n.y]), [[300, 200], [380, 200]]);
  assert.equal(ed.dirty, true);
});

test('the save answer gives the members the stages the server stored', () => {
  const m = model();
  const { instance, nodes } = m.addStack('prelude-collector', { x: 0, y: 0 });
  const server = { create: { 'wait-for': [{ node: 'collector1-db', stage: 'healthy' }, { node: 'r9', stage: 'healthy' }] } };
  m.applySave({
    topology_version: 1,
    ids: { [instance.id]: 9, [nodes[0].id]: 41, [nodes[1].id]: 42 },
    topology: { nodes: [{ id: 41, stages: server, forwards: [], volumes: [] }, { id: 42, stages: {}, forwards: [], volumes: [] }] },
  });
  assert.deepEqual(m.node(nodes[0].uid).stages, server);
  assert.deepEqual(m.node(nodes[1].uid).stages, {});
});

test('renaming an instance renames its members and the wait-for that points at them', () => {
  const m = model();
  const { instance, nodes } = m.addStack('prelude-collector', { x: 0, y: 0 });
  assert.equal(m.renameInstance(instance.uid, 'maestro'), true);
  assert.equal(instance.name, 'maestro');
  assert.deepEqual(nodes.map((n) => n.name), ['maestro', 'maestro-db']);
  assert.deepEqual(nodes[0].stages, { create: { 'wait-for': [{ node: 'maestro-db', stage: 'healthy' }] } });
  assert.equal(m.renameInstance(instance.uid, 'maestro'), false);
  // Wait-for lines typed and not saved yet follow the rename too.
  const other = m.addNode('srl', { x: 300, y: 0 });
  m.setNodeField(other.uid, 'stages', 'maestro-db:healthy\nconfigure: maestro:create\nr9:exit');
  m.renameInstance(instance.uid, 'tools');
  assert.equal(other.stages, 'tools-db:healthy\nconfigure: tools:create\nr9:exit');
});

test('an instance name is not checked here: an invalid or taken one goes to the server', () => {
  // The server reports it (stacks invalid_name, duplicate_name; validation duplicate_name).
  const m = model();
  const first = m.addStack('prelude-collector', { x: 0, y: 0 });
  const second = m.addStack('prelude-collector', { x: 300, y: 0 });
  assert.equal(m.renameInstance(first.instance.uid, second.instance.name), true);
  assert.deepEqual(m.toPayload().stacks.map((s) => s.name), [second.instance.name, second.instance.name]);
});
