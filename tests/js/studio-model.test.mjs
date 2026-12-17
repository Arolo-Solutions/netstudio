// Unit tests of the studio topology model (static/js/studio/model.js), run by `make js-test`
// with `node --test` (no npm dependency).
import { test } from 'node:test';
import assert from 'node:assert/strict';

import {
  StudioError, StudioModel, formatEnv, formatExec, memoryFromGb, savedIssues, snap, snapPoint,
} from '../../static/js/studio/model.js';
import { serverTemplate } from './studio-fixtures.mjs';

const TEMPLATES = [
  {
    slug: 'srl', name: 'SRL', category: 'router', vendor: 'Nokia', kind: 'nokia_srlinux',
    netmap_type: 'router', default_image: 'ghcr.io/nokia/srlinux:25.7.1', if_pattern: 'e1-{n}',
    if_max: 2, cpu: 2, memory_mb: 4096, enabled: true, env: { A: '1' },
    forwards: [{ port: 22, protocol: 'tcp', description: 'SSH' }], volumes: [],
  },
  {
    slug: 'web', name: 'Web', category: 'app', vendor: 'Generic', kind: 'linux',
    netmap_type: 'server', default_image: 'nginx:1.29-alpine', if_pattern: 'eth{n}', if_max: 4,
    cpu: 1, memory_mb: 256, enabled: true, env: {}, forwards: [],
    volumes: [{ name: 'html', path: '/usr/share/nginx/html' }],
  },
  {
    slug: 'old', name: 'Old', category: 'router', vendor: 'X', kind: 'linux', netmap_type: 'router',
    default_image: 'old:1', if_pattern: 'e{n}', if_max: 1, cpu: 1, memory_mb: 1, enabled: false,
    env: {}, forwards: [], volumes: [],
  },
].map(serverTemplate);
const PREFIX = { router: 'r', firewall: 'fw', app: 'app' };

function stored() {
  return {
    expected_version: 4,
    lab: { mgmt_outbound: false, update_images_at_start: true, mgmt_subnet: '172.20.3.0/24' },
    nodes: [
      { id: 41, name: 'r1', template: 'srl', image_reference: 'ghcr.io/nokia/srlinux:25.7.1', label: '',
        cpu: 2, memory_mb: 4096, env: {}, startup_choice: 'latest', startup_version: null, mgmt_on: true,
        mgmt_mode: 'auto', mgmt_ipv4: null, x: 0, y: 0, runtime_state: 'unknown', forwards: [], volumes: [] },
      { id: 42, name: 'r2', template: 'srl', image_reference: 'ghcr.io/nokia/srlinux:25.7.1', label: '',
        cpu: 2, memory_mb: 4096, env: {}, startup_choice: 'latest', startup_version: null, mgmt_on: true,
        mgmt_mode: 'auto', mgmt_ipv4: null, x: 200, y: 0, runtime_state: 'unknown', forwards: [], volumes: [] },
    ],
    links: [{ id: 7, a_node: 41, a_interface: 'e1-1', b_node: 42, b_interface: 'e1-1', label: '', mtu: null }],
    layout: {},
  };
}

function empty() {
  return { expected_version: 0, lab: {}, nodes: [], links: [], layout: {} };
}

test('snap rounds to the grid', () => {
  assert.equal(snap(14), 10);
  assert.equal(snap(15), 20);
  assert.deepEqual(snapPoint({ x: -4, y: 104.9 }), { x: -0, y: 100 });
});

test('a stored topology gets string uids and node uids on its links', () => {
  const m = new StudioModel(stored(), TEMPLATES, PREFIX);
  assert.deepEqual([...m.nodes.keys()], ['41', '42']);
  const l = m.link('7');
  assert.equal(l.a, '41');
  assert.equal(l.b, '42');
  assert.deepEqual(m.freeInterfaces('41'), ['e1-2']);
});

test('addNode takes the template defaults and the first free name', () => {
  const m = new StudioModel(stored(), TEMPLATES, PREFIX);
  const n = m.addNode('srl', { x: 10, y: 20 });
  assert.equal(n.name, 'r3');
  assert.equal(n.id, n.uid);
  assert.match(n.id, /^new-\d+$/);
  assert.equal(n.image_reference, 'ghcr.io/nokia/srlinux:25.7.1');
  assert.deepEqual(n.env, { A: '1' });
  assert.equal(n.forwards.length, 1);
  assert.equal(n.forwards[0].host_port, null);
  assert.match(n.forwards[0].id, /^new-\d+$/);
  assert.notEqual(n.forwards[0].id, n.id);
  const app = m.addNode('web', { x: 0, y: 0 });
  assert.equal(app.name, 'app1');
  assert.deepEqual(app.volumes.map((v) => v.name), ['html']);
  m.removeNode('41');
  assert.equal(m.addNode('srl', { x: 0, y: 0 }).name, 'r1');
});

test('addNode refuses a disabled or unknown template', () => {
  const m = new StudioModel(empty(), TEMPLATES, PREFIX);
  assert.throws(() => m.addNode('old', { x: 0, y: 0 }), StudioError);
  assert.throws(() => m.addNode('nope', { x: 0, y: 0 }), StudioError);
});

test('addLink picks the next free interface on each side', () => {
  const m = new StudioModel(empty(), TEMPLATES, PREFIX);
  const a = m.addNode('srl', { x: 0, y: 0 });
  const b = m.addNode('web', { x: 100, y: 0 });
  const l1 = m.addLink(a.uid, b.uid);
  assert.deepEqual([l1.a_interface, l1.b_interface], ['e1-1', 'eth1']);
  const l2 = m.addLink(b.uid, a.uid);
  assert.deepEqual([l2.a_interface, l2.b_interface], ['eth2', 'e1-2']);
  assert.equal(m.linkRefusal(a.uid, b.uid), `No free interface left on ${a.name}.`);
  assert.throws(() => m.addLink(a.uid, b.uid), /No free interface left on r1/);
  m.removeLink(l1.uid);
  assert.deepEqual(m.freeInterfaces(a.uid), ['e1-1']);
});

test('removeNode takes its links with it', () => {
  const m = new StudioModel(stored(), TEMPLATES, PREFIX);
  const links = m.removeNode('42');
  assert.deepEqual(links.map((l) => l.uid), ['7']);
  assert.equal(m.links.size, 0);
  assert.equal(m.nodes.size, 1);
});

test('moveNode reports a change only', () => {
  const m = new StudioModel(stored(), TEMPLATES, PREFIX);
  assert.equal(m.moveNode('41', 0, 0), false);
  assert.equal(m.moveNode('41', 10, 0), true);
  assert.equal(m.node('41').x, 10);
});

test('mapData draws nodes and links with their uids and interfaces', () => {
  const m = new StudioModel(stored(), TEMPLATES, PREFIX);
  const d = m.mapData();
  assert.deepEqual(d.devices[0], {
    id: '41', name: 'r1', type: 'router', status: 'unknown', position: { x: 0, y: 0 },
    vendor: 'Nokia', model: 'SRL',
    tooltip: {
      title: 'r1',
      rows: [{ key: 'Template', value: 'SRL' }, { key: 'Image', value: 'ghcr.io/nokia/srlinux:25.7.1' }],
    },
  });
  const { tooltip, ...link } = d.links[0];
  assert.deepEqual(link, {
    id: '7', source: { device: '41', interface: 'e1-1' }, target: { device: '42', interface: 'e1-1' },
  });
  // The tooltip names both ends with their interfaces, from NetMap's link (no empty Status row).
  const drawn = { ...link, sourceDevice: { name: 'r1' }, targetDevice: { name: 'r2' } };
  assert.equal(tooltip.title(drawn), 'r1 \u2194 r2');
  assert.deepEqual(tooltip.rows(drawn), [{ key: 'r1', value: 'e1-1' }, { key: 'r2', value: 'e1-1' }]);
});

test('a device has its own hover rows, without a runtime status', () => {
  const m = new StudioModel(stored(), TEMPLATES, PREFIX);
  const d = m.device(m.node('41'));
  assert.equal(d.tooltip.title, 'r1');
  assert.deepEqual(d.tooltip.rows.map((r) => r.key), ['Template', 'Image']);
});

test('toPayload is the PUT topology body, node ids of the payload on the links', () => {
  const m = new StudioModel(stored(), TEMPLATES, PREFIX);
  const n = m.addNode('web', { x: 5, y: 6 });
  const l = m.addLink('41', n.uid);
  m.layout = { zoom: 2, pan: { x: 1, y: 2 } };
  const body = m.toPayload();
  assert.equal(body.expected_version, 4);
  assert.deepEqual(body.lab, { mgmt_outbound: false, update_images_at_start: true });
  assert.deepEqual(body.layout, { zoom: 2, pan: { x: 1, y: 2 } });
  assert.equal(body.nodes.length, 3);
  assert.ok(body.nodes.every((x) => !('uid' in x) && !('runtime_state' in x)));
  const sent = body.links.find((x) => x.id === l.id);
  assert.deepEqual(sent, { id: l.id, a_node: 41, a_interface: 'e1-2', b_node: n.id, b_interface: 'eth1', label: '', mtu: null });
});

test('applySave swaps client ids for row ids and keeps the uids', () => {
  const m = new StudioModel(empty(), TEMPLATES, PREFIX);
  const a = m.addNode('srl', { x: 0, y: 0 });
  const b = m.addNode('web', { x: 0, y: 0 });
  const l = m.addLink(a.uid, b.uid);
  const ids = { [a.id]: 101, [a.forwards[0].id]: 102, [b.id]: 103, [b.volumes[0].id]: 104, [l.id]: 105 };
  m.applySave({ topology_version: 1, ids });
  assert.equal(m.expectedVersion, 1);
  assert.equal(m.node(a.uid).id, 101);
  assert.equal(m.node(a.uid).forwards[0].id, 102);
  assert.equal(m.node(b.uid).volumes[0].id, 104);
  assert.equal(m.link(l.uid).id, 105);
  const body = m.toPayload();
  assert.deepEqual([body.links[0].a_node, body.links[0].b_node], [101, 103]);
  // A node added after the save gets a client id not used before.
  const c = m.addNode('srl', { x: 0, y: 0 });
  assert.ok(!Object.keys(ids).includes(c.id));
});

// Inspector edits.

test('setNodeField writes the payload fields, GB typed for memory', () => {
  const m = new StudioModel(stored(), TEMPLATES, PREFIX);
  assert.equal(m.setNodeField('41', 'name', ' spine1 '), true);
  assert.equal(m.node('41').name, 'spine1');
  assert.equal(m.setNodeField('41', 'name', 'spine1'), false);
  m.setNodeField('41', 'cpu', '1,5');
  assert.equal(m.node('41').cpu, '1,5', 'sent as typed, read by the server');
  m.setNodeField('41', 'memory_mb', '2');
  assert.equal(m.node('41').memory_mb, 2048);
  m.setNodeField('41', 'mgmt_ipv4', '  ');
  assert.equal(m.node('41').mgmt_ipv4, null);
  m.setNodeField('41', 'label', 'core');
  assert.equal(m.deviceName(m.node('41')), 'spine1 · core');
  // The management network view adds the node address, only when it has one.
  assert.equal(m.deviceName(m.node('41'), true), 'spine1 · core');
  m.node('41').mgmt_ipv4 = '172.20.3.11';
  assert.equal(m.deviceName(m.node('41'), true), 'spine1 · core · 172.20.3.11');
  assert.equal(m.device(m.node('41'), true).name, 'spine1 · core · 172.20.3.11');
  assert.equal(m.deviceName(m.node('41')), 'spine1 · core');
  m.node('41').mgmt_ipv4 = null;
  assert.equal(m.toPayload().nodes[0].memory_mb, 2048);
});

test('a value typed is kept as typed, whatever its shape: the server reads it', () => {
  // The line and number rules are the server's (payload.read_env, read_wait_for, read_number;
  // apps/labs/tests/test_payload_text.py).
  const m = new StudioModel(stored(), TEMPLATES, PREFIX);
  assert.equal(m.setNodeField('41', 'cpu', 'two'), true);
  assert.equal(m.node('41').cpu, 'two');
  m.setNodeField('41', 'memory_mb', 'lots');
  m.setNodeField('41', 'env', 'NOEQUAL\nFOO=1\nFOO=2');
  m.setNodeField('41', 'stages', 'r2');
  m.setNodeField('41', 'startup_delay', 'soon');
  m.setLinkField('7', 'mtu', '1500.5');
  const sent = m.toPayload();
  assert.deepEqual(
    [sent.nodes[0].cpu, sent.nodes[0].memory_mb, sent.nodes[0].env, sent.nodes[0].stages, sent.nodes[0].startup_delay, sent.links[0].mtu],
    ['two', 'lots', 'NOEQUAL\nFOO=1\nFOO=2', 'r2', 'soon', '1500.5'],
  );
  assert.throws(() => m.setNodeField('41', 'nope', 1), StudioError);
});

test('memory is typed in GB: a number is converted to MB, any other text sent as typed', () => {
  assert.equal(memoryFromGb('2'), 2048);
  assert.equal(memoryFromGb(' 0,5 '), 512);
  assert.equal(memoryFromGb('1.5'), 1536);
  assert.equal(memoryFromGb('abc'), 'abc');
  assert.equal(memoryFromGb(''), '');
});

test('environment lines and the startup choice', () => {
  assert.equal(formatEnv({ A: '1', B: '2' }), 'A=1\nB=2');
  assert.equal(formatEnv('A=1\nbad'), 'A=1\nbad', 'a text typed shows as typed');
  const m = new StudioModel(stored(), TEMPLATES, PREFIX);
  m.setNodeField('41', 'startup', 'version:12');
  assert.equal(m.node('41').startup_choice, 'version');
  assert.equal(m.node('41').startup_version, 12);
  m.setNodeField('41', 'startup', 'template');
  assert.deepEqual([m.node('41').startup_choice, m.node('41').startup_version], ['template', null]);
});

test('an app taken off the management network: its address is not drawn, the save drops it', () => {
  const m = new StudioModel(empty(), TEMPLATES, PREFIX);
  const app = m.addNode('web', { x: 0, y: 0 });
  app.mgmt_ipv4 = '172.20.3.11';
  assert.equal(m.onMgmt(app), true);
  m.setNodeField(app.uid, 'mgmt_on', false);
  assert.equal(m.onMgmt(app), false);
  assert.equal(m.deviceName(app, true), app.name, 'not drawn off the network');
  // The server drops the automatic address (save.py): the model takes it back from the save.
  m.applySave({ ids: { [app.id]: 7 }, topology_version: 2, topology: { nodes: [{ id: 7, mgmt_ipv4: null, forwards: [], volumes: [] }] } });
  assert.equal(app.mgmt_ipv4, null);
  const r = m.addNode('srl', { x: 0, y: 0 });
  r.mgmt_on = false;
  assert.equal(m.onMgmt(r), true, 'routers are always on it');
});

test('link interfaces and options', () => {
  const m = new StudioModel(stored(), TEMPLATES, PREFIX);
  assert.deepEqual(m.freeInterfaces('41', '7'), ['e1-1', 'e1-2']);
  m.setLinkField('7', 'a_interface', 'e1-2');
  m.setLinkField('7', 'mtu', '9000');
  assert.equal(m.link('7').mtu, '9000', 'sent as typed, read by the server');
  m.setLinkField('7', 'mtu', '');
  assert.equal(m.link('7').mtu, '', 'blank: the default MTU');
  assert.equal(m.toPayload().links[0].a_interface, 'e1-2');
});

test('forwards: added and removed, pending on a deployed lab', () => {
  const data = stored();
  data.nodes[0].forwards = [
    { id: 3, node_port: 22, protocol: 'tcp', host_port: 20022, description: 'SSH', status: 'deployed' },
    { id: 4, node_port: 830, protocol: 'tcp', host_port: 20830, description: '', status: 'pending_add' },
  ];
  const m = new StudioModel(data, TEMPLATES, PREFIX);
  const f = m.addForward('41', { node_port: '443', protocol: 'tcp', description: ' Web ' }, true);
  assert.deepEqual([f.status, f.host_port, f.description], ['pending_add', null, 'Web']);
  assert.equal(m.removeForward('41', '3', true), true);
  assert.equal(m.node('41').forwards.find((x) => x.id === 3).status, 'pending_remove');
  assert.equal(m.removeForward('41', '3', true), false, 'already pending removal');
  assert.equal(m.removeForward('41', '4', true), true);
  assert.equal(m.node('41').forwards.some((x) => x.id === 4), false, 'a pending rule just goes');
  const sent = m.toPayload().nodes[0].forwards;
  assert.deepEqual(sent.map((x) => x.node_port), ['443'], 'a rule pending removal leaves the payload');
  assert.ok(sent.every((x) => !('removed' in x)));
});

test('a forward out of 1-65535, already forwarded or with a long name is added: the server reports it', () => {
  // "Add then flag": the studio adds what is typed, the server validation reports
  // invalid_forward_port, forward_used_twice, too_long on the row `forwards.<id>`
  // (apps/labs/tests/test_studio_rules.py).
  const m = new StudioModel(stored(), TEMPLATES, PREFIX);
  m.addForward('41', { node_port: '22', protocol: 'tcp' });
  for (const port of ['0', '70000', '22']) m.addForward('41', { node_port: port, protocol: 'tcp' });
  const long = m.addForward('41', { node_port: '8080', protocol: 'tcp', description: 'x'.repeat(200) });
  assert.equal(long.description.length, 200);
  const half = m.addForward('41', { node_port: ' 22.5 ', protocol: 'tcp' });
  assert.equal(half.node_port, '22.5', 'not a whole number: added as typed, the server reports it');
  assert.deepEqual(m.toPayload().nodes[0].forwards.map((f) => f.node_port), ['22', '0', '70000', '22', '8080', '22.5']);
});

test('a rule stored as pending removal never goes back in the payload', () => {
  const data = stored();
  data.nodes[0].forwards = [
    { id: 3, node_port: 22, protocol: 'tcp', host_port: 20022, description: 'SSH', status: 'pending_remove' },
    { id: 4, node_port: 80, protocol: 'tcp', host_port: 20080, description: '', status: 'deployed' },
  ];
  const m = new StudioModel(data, TEMPLATES, PREFIX);
  assert.deepEqual(m.toPayload().nodes[0].forwards.map((x) => x.id), [4]);
  assert.equal(m.node('41').forwards.length, 2, 'still listed, with its badge');
});

test('a pasted node never lands on another node', () => {
  const m = new StudioModel(stored(), TEMPLATES, PREFIX);
  m.addNode('srl', { x: 60, y: 60 }); // takes the spot one step down-right of r1
  const copy = m.copyNodes(['41']);
  const placed = [];
  for (let i = 0; i < 4; i += 1) placed.push(...m.pasteNodes(copy, 60).nodes);
  const all = [...m.nodes.values()];
  for (const node of placed) {
    const near = all.filter((n) => n !== node && Math.abs(n.x - node.x) < 60 && Math.abs(n.y - node.y) < 60);
    assert.deepEqual(near.map((n) => n.name), [], `${node.name} at ${node.x},${node.y} is free`);
  }
  assert.equal(Math.max(Math.abs(placed[0].x), Math.abs(placed[0].y)), 60, 'one step from r1');
  assert.deepEqual([m.pasteNodes(m.copyNodes(['42']), 60).nodes[0].x], [260], 'down-right when free');
});

test('copy and paste nodes with the links between them', () => {
  const data = stored();
  data.nodes[0].mgmt_mode = 'fixed';
  data.nodes[0].mgmt_ipv4 = '172.20.3.50';
  data.nodes[0].label = 'core';
  data.nodes[0].forwards = [
    { id: 3, node_port: 22, protocol: 'tcp', host_port: 20022, description: 'SSH', status: 'deployed' },
  ];
  const m = new StudioModel(data, TEMPLATES, PREFIX);
  const copy = m.copyNodes(['41', '42']);
  const { nodes, links } = m.pasteNodes(copy, 60);
  assert.deepEqual(nodes.map((n) => n.name), ['r3', 'r4']);
  assert.deepEqual([nodes[0].x, nodes[0].y, nodes[0].label], [60, 60, 'core']);
  assert.deepEqual([nodes[0].mgmt_mode, nodes[0].mgmt_ipv4], ['auto', null]);
  assert.deepEqual(nodes[0].forwards.map((f) => [f.node_port, f.host_port]), [[22, null]]);
  assert.equal(links.length, 1);
  assert.deepEqual([links[0].a, links[0].b], [nodes[0].uid, nodes[1].uid]);
  assert.equal(m.nodes.size, 4);
  assert.equal(m.copyNodes(['41']).links.length, 0, 'a link to a node left out is not copied');
  const sent = m.toPayload();
  assert.equal(sent.nodes.length, 4);
  assert.ok(sent.nodes.every((n) => !('runtime_state' in n)));
});

test('a pasted node keeps the web app of its forwards (issue #4)', () => {
  const data = stored();
  data.nodes[0].forwards = [
    { id: 3, node_port: 4060, protocol: 'tcp', host_port: 20019, description: 'Maestro', web: 'https', status: 'deployed' },
    { id: 4, node_port: 22, protocol: 'tcp', host_port: 20022, description: 'SSH', status: 'deployed' },
  ];
  const m = new StudioModel(data, TEMPLATES, PREFIX);
  const { nodes } = m.pasteNodes(m.copyNodes(['41']), 60);
  assert.deepEqual(nodes[0].forwards.map((f) => [f.node_port, f.web]), [[4060, 'https'], [22, undefined]]);
  const sent = m.toPayload().nodes.find((n) => n.name === nodes[0].name);
  assert.equal(JSON.parse(JSON.stringify(sent)).forwards[1].web, undefined, 'no web: inherited on save');
});

test('the issues of a save answer target the row ids of the new elements', () => {
  const m = new StudioModel(empty(), TEMPLATES, PREFIX);
  const r = m.addNode('srl', { x: 0, y: 0 });
  const answer = {
    topology_version: 1, ids: { [r.id]: 41 },
    errors: [], warnings: [{ target: `node:${r.id}`, field: null, code: 'node_without_links', message: 'x' },
      { target: 'lab', field: null, code: 'memory_above_free', message: 'y' }],
  };
  m.applySave(answer);
  const issues = savedIssues(answer);
  assert.deepEqual(issues.warnings.map((i) => i.target), ['node:41', 'lab']);
  assert.equal(m.findByPayloadId('node', '41'), r);
});

test('the issue of a new volume follows its row id after the save', () => {
  const answer = {
    topology_version: 1, ids: { 'new-1': 41, 'new-2': 7 },
    errors: [{ target: 'node:new-1', field: 'volumes.new-2', code: 'volume_name_used_twice', message: 'x' },
      { target: 'node:new-1', field: 'volumes', code: 'volume_not_app', message: 'y' }],
    warnings: [],
  };
  const issues = savedIssues(answer);
  assert.deepEqual(issues.errors.map((i) => [i.target, i.field]), [['node:41', 'volumes.7'], ['node:41', 'volumes']]);
});

test('volumes are added and removed', () => {
  const m = new StudioModel(empty(), TEMPLATES, PREFIX);
  const app = m.addNode('web', { x: 0, y: 0 });
  const v = m.addVolume(app.uid, { name: ' data ', path: '/data' });
  assert.equal(v.name, 'data');
  assert.equal(app.volumes.length, 2);
  // A volume without a name or with a relative path is added: the server reports it on its row.
  m.addVolume(app.uid, { name: '', path: 'data' });
  assert.equal(app.volumes.length, 3);
  assert.equal(m.removeVolume(app.uid, v.id), v);
  assert.equal(m.removeVolume(app.uid, v.id), null);
});

test('mgmt outbound and elements by payload id', () => {
  const m = new StudioModel(stored(), TEMPLATES, PREFIX);
  assert.equal(m.setLabField('mgmt_outbound', true), true);
  assert.equal(m.toPayload().lab.mgmt_outbound, true);
  const r = m.addNode('srl', { x: 0, y: 0 });
  assert.equal(m.findByPayloadId('node', r.id), r);
  m.applySave({ topology_version: 5, ids: { [r.id]: 99 } });
  assert.equal(m.findByPayloadId('node', '99'), r);
  assert.equal(m.findByPayloadId('link', '7').uid, '7');
  assert.equal(m.findByPayloadId('lab', ''), null);
});

test('applySave takes the host ports and states the server stored', () => {
  const m = new StudioModel(stored(), TEMPLATES, PREFIX);
  const f = m.addForward('41', { node_port: 22, protocol: 'tcp' });
  const kept = stored();
  kept.nodes[0].forwards = [{ id: 70, node_port: 22, protocol: 'tcp', host_port: 20001, description: '', status: 'deployed' }];
  m.applySave({ topology_version: 5, ids: { [f.id]: 70 }, topology: kept });
  assert.deepEqual([f.id, f.host_port, f.status], [70, 20001, 'deployed']);
  m.applySave({ topology_version: 6, ids: {}, topology: stored() });
  assert.equal(m.node('41').forwards.length, 0, 'a rule the server no longer has leaves the list');
});

test('applySave keeps a rule added while the save was on its way', () => {
  const m = new StudioModel(stored(), TEMPLATES, PREFIX);
  const sent = m.toPayload();
  const late = m.addForward('41', { node_port: 830, protocol: 'tcp' });
  m.applySave({ topology_version: 5, ids: {}, topology: { ...stored(), expected_version: 5 } });
  assert.deepEqual(m.node('41').forwards.map((f) => f.id), [late.id], 'not in the saved payload, still to save');
  assert.equal(sent.nodes[0].forwards.length, 0);
});

test('+ puts a node on the free spot nearest to the middle, clear of nodes and links', () => {
  const m = new StudioModel(empty(), TEMPLATES, PREFIX);
  const a = m.addNode('srl', { x: -120, y: 0 });
  const b = m.addNode('srl', { x: 120, y: 0 });
  m.addLink(a.uid, b.uid);
  m.addNode('srl', { x: 0, y: 40 });
  assert.equal(m.isFreeSpot({ x: 0, y: 0 }, 60), false, 'on the link and next to a node');
  assert.equal(m.isFreeSpot({ x: 40, y: 0 }, 60), false, 'on the link');
  const { point, visible } = m.freeSpot({ x: 0, y: 0 }, 60);
  assert.ok(visible);
  assert.ok(m.isFreeSpot(point, 60));
  for (const n of m.nodes.values()) {
    assert.ok(Math.abs(n.x - point.x) >= 60 || Math.abs(n.y - point.y) >= 60, `clear of ${n.name}`);
  }
  const far = m.freeSpot({ x: 0, y: 0 }, 60, (p) => p.y < -1000);
  assert.equal(far.visible, false, 'no free spot in view: the first free one outside');
});

test('a snapshot of the edits comes back on the same topology version only', () => {
  const m = new StudioModel(stored(), TEMPLATES, PREFIX);
  const added = m.addNode('srl', { x: 300, y: 0 });
  m.addLink('41', added.uid);
  const snap = JSON.parse(JSON.stringify(m.snapshot()));
  const fresh = new StudioModel(stored(), TEMPLATES, PREFIX);
  assert.equal(fresh.restore(snap), true);
  assert.equal(fresh.nodes.size, m.nodes.size);
  assert.equal(fresh.links.size, m.links.size);
  assert.notEqual(fresh.addNode('srl', { x: 0, y: 300 }).id, added.id, 'new client ids do not collide');
  const later = stored();
  later.expected_version = (later.expected_version || 0) + 1;
  const other = new StudioModel(later, TEMPLATES, PREFIX);
  assert.equal(other.restore(snap), false, 'saved by someone since: not restored');
  assert.equal(other.nodes.size, later.nodes.length);
});

test('a draft put over a newer version keeps that version, deleted rows come back as new', () => {
  const m = new StudioModel(stored(), TEMPLATES, PREFIX);
  m.setNodeField('42', 'label', 'collector-v2');
  const snap = JSON.parse(JSON.stringify(m.snapshot()));
  // Someone else saved since: r2 and the link are gone, version 5.
  const later = stored();
  later.expected_version = 5;
  later.nodes = later.nodes.slice(0, 1);
  later.links = [];
  const other = new StudioModel(later, TEMPLATES, PREFIX);
  assert.equal(other.restore(snap, { over: true }), true);
  assert.equal(other.expectedVersion, 5, 'the save goes over the version now stored');
  assert.equal(other.node('41').id, 41, 'a node still stored keeps its row');
  assert.match(String(other.node('42').id), /^new-\d+$/, 'a node deleted since is created again');
  assert.equal(other.node('42').label, 'collector-v2');
  const payload = other.toPayload();
  assert.match(String(payload.links[0].id), /^new-\d+$/);
  assert.equal(payload.links[0].b_node, other.node('42').id);
});

test('exec commands: one per line, sent as typed, read by the server', () => {
  assert.equal(formatExec(['a', 'b']), 'a\nb');
  assert.equal(formatExec(undefined), '');
  assert.equal(formatExec('a\n\nb'), 'a\n\nb');
  const m = new StudioModel(stored(), TEMPLATES, PREFIX);
  assert.equal(m.setNodeField('41', 'exec', 'echo one\necho two'), true);
  assert.equal(m.toPayload().nodes[0].exec, 'echo one\necho two');
  const added = m.addNode('srl', { x: 0, y: 0 });
  assert.deepEqual(added.exec, []);
});

// ---- the packs of the lab: drawn by the server (StudioPacksView), never in the payload ----

const TOOL = {
  slug: 'tool', name: 'Tool', vendor: 'Arolo', logo: 'arolo', enabled: true, instance_name: 'tool',
  web: 'app', login: '', packs: [1, 4, 5],
  members: [{ key: 'app', icon: '', node: { template: 'web', image_reference: 'nginx:1.29-alpine', cpu: 1,
    memory_mb: 256, env: {}, forwards: [], volumes: [], files: [], wait_for: [] } }],
};

test('the payload of an instance carries no packs, old data or not', () => {
  const payload = empty();
  payload.stacks = [{ id: 5, stack: 'tool', name: 'tool1', packs: [3] }];
  const m = new StudioModel(payload, TEMPLATES, PREFIX, [TOOL]);
  assert.deepEqual(m.toPayload().stacks, [{ id: 5, stack: 'tool', name: 'tool1' }]);
});

test('a node icon overrides the template icon and goes in the payload; empty is the default', () => {
  const templates = TEMPLATES.map((t) => (t.slug === 'srl' ? { ...t, netmap_type: 'tpl-srl' } : t));
  const m = new StudioModel(stored(), templates, PREFIX);
  assert.equal(m.device(m.node('41')).type, 'tpl-srl');
  assert.equal(m.setNodeField('41', 'icon', ' switch '), true);
  assert.equal(m.device(m.node('41')).type, 'switch');
  assert.equal(m.toPayload().nodes.find((n) => n.id === 41).icon, 'switch');
  m.setNodeField('41', 'icon', '');
  assert.equal(m.device(m.node('41')).type, 'tpl-srl');
  const added = m.addNode('srl', { x: 0, y: 0 });
  assert.equal(added.icon, '');
});

test('a removal made since the last save is taken back; a saved one is not', () => {
  // A regression: unticking then ticking a service again left the rule pending removal
  // and added a second rule on the same port.
  const data = stored();
  data.nodes[0].forwards = [
    { id: 3, node_port: 22, protocol: 'tcp', host_port: 20022, description: 'SSH', status: 'deployed' },
    { id: 5, node_port: 830, protocol: 'tcp', host_port: 20830, description: '', status: 'pending_remove' },
  ];
  const m = new StudioModel(data, TEMPLATES, PREFIX);
  assert.equal(m.removeForward('41', '3', true), true);
  assert.equal(m.restoreForward('41', '3'), true);
  const rule = m.node('41').forwards.find((x) => x.id === 3);
  assert.deepEqual([rule.status, rule.removed], ['deployed', false]);
  assert.deepEqual(m.toPayload().nodes[0].forwards.map((x) => x.node_port), [22]);
  assert.equal(m.restoreForward('41', '3'), false, 'nothing left to take back');
  assert.equal(m.restoreForward('41', '5'), false, 'a removal already saved stays');
});
