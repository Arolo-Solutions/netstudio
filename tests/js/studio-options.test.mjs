// Unit tests of the Advanced fields and node files of the studio model,
// run by `make js-test` with `node --test`.
import { test } from 'node:test';
import assert from 'node:assert/strict';

import {
  StudioModel, fileContent, fileSize, formatAdvanced, formatWaitFor,
} from '../../static/js/studio/model.js';
import { serverTemplate } from './studio-fixtures.mjs';

const TEMPLATES = [{
  slug: 'srl', name: 'SRL', category: 'router', vendor: 'Nokia', kind: 'nokia_srlinux',
  netmap_type: 'router', default_image: 'srl:1', if_pattern: 'e1-{n}', if_max: 2, cpu: 2,
  memory_mb: 4096, enabled: true, env: {}, forwards: [], volumes: [],
}].map(serverTemplate);

function model() {
  return new StudioModel({ expected_version: 1, lab: {}, nodes: [], links: [], layout: {} }, TEMPLATES, { router: 'r' });
}

test('wait for: the stored stages shown as node:stage lines, a text typed as typed', () => {
  // The lines are read by the server (payload.read_wait_for, apps/labs/tests/test_payload_text.py).
  const stages = {
    create: { 'wait-for': [{ node: 'r2', stage: 'healthy' }] },
    configure: { 'wait-for': [{ node: 'r3', stage: 'create' }] },
  };
  assert.equal(formatWaitFor(stages), 'r2:healthy\nconfigure: r3:create');
  assert.equal(formatWaitFor('r2'), 'r2');
  const m = model();
  const n = m.addNode('srl', { x: 0, y: 0 });
  assert.equal(m.setNodeField(n.uid, 'stages', 'r2:healthy\nbad line'), true);
  assert.equal(m.toPayload().nodes[0].stages, 'r2:healthy\nbad line');
});

test('advanced: sent as typed, read by the server', () => {
  const m = model();
  const n = m.addNode('srl', { x: 0, y: 0 });
  m.setNodeField(n.uid, 'advanced', '{"user": "root"}');
  assert.equal(m.toPayload().nodes[0].advanced, '{"user": "root"}');
  assert.equal(formatAdvanced({}), '');
  assert.equal(formatAdvanced('shm-size: 1GB'), 'shm-size: 1GB');
  assert.equal(formatAdvanced({ user: 'root' }), '{\n  "user": "root"\n}');
});

test('a new node has the defaults; fields, credentials and license are set', () => {
  const m = model();
  const n = m.addNode('srl', { x: 0, y: 0 });
  assert.equal(n.type, '');
  assert.deepEqual(n.credentials, { username: '', password: '' });
  assert.equal(n.license, null);
  assert.deepEqual(n.files, []);
  assert.equal(m.setNodeField(n.uid, 'type', ' ixr-d2l '), true);
  assert.equal(m.setNodeField(n.uid, 'credentials_username', 'admin'), true);
  assert.equal(m.setNodeField(n.uid, 'credentials_password', 'pw'), true);
  assert.equal(m.setNodeField(n.uid, 'startup_delay', 'soon'), true, 'kept as typed: the server reports it');
  assert.equal(m.setNodeField(n.uid, 'startup_delay', '30'), true);
  assert.equal(m.setNodeField(n.uid, 'suppress_startup_config', true), true);
  m.setLicense(n.uid, { filename: 'srl.key', content: 'KEY\n' });
  const sent = m.toPayload().nodes[0];
  assert.equal(sent.type, 'ixr-d2l');
  assert.deepEqual(sent.credentials, { username: 'admin', password: 'pw' });
  assert.equal(sent.startup_delay, '30');
  assert.deepEqual(sent.license, { filename: 'srl.key', content: 'KEY\n' });
  m.applySave({ ids: { [n.id]: 7 }, topology_version: 2, topology: { nodes: [{ id: 7, license: { filename: 'srl.key' }, forwards: [], volumes: [] }] } });
  assert.deepEqual(m.node(n.uid).license, { filename: 'srl.key' }, 'the text is not kept once saved');
  assert.equal(m.removeLicense(n.uid), true);
  assert.equal(m.toPayload().nodes[0].license, null);
});

test('node files: add, edit, remove, ids applied by a save, new ids on paste', () => {
  const m = model();
  const n = m.addNode('srl', { x: 0, y: 0 });
  // A relative path is added: the server reports it on the row of the file (files.<id>).
  m.removeFile(n.uid, m.addFile(n.uid, { name: 'x', path: 'relative' }).id);
  const f = m.addFile(n.uid, { name: 'launch.py', path: '/launch.py', content: 'print(1)\n' });
  assert.equal(f.read_only, true);
  assert.equal(m.setFileField(n.uid, f.id, 'content', 'print(2)\n'), true);
  assert.equal(m.setFileField(n.uid, f.id, 'read_only', false), true);
  m.applySave({ ids: { [n.id]: 7, [f.id]: 70 }, topology_version: 2, topology: { nodes: [] } });
  assert.equal(m.node(n.uid).files[0].id, 70);
  const copy = m.pasteNodes(m.copyNodes([n.uid]), 20);
  assert.notEqual(copy.nodes[0].files[0].id, 70);
  assert.equal(copy.nodes[0].license, null);
  assert.equal(m.removeFile(n.uid, 70).name, 'launch.py');
  assert.deepEqual(m.node(n.uid).files, []);
});

test('file content: text when UTF-8, base64 otherwise; sizes', () => {
  assert.deepEqual(fileContent(new TextEncoder().encode('héllo')), { encoding: 'text', content: 'héllo' });
  const binary = fileContent(new Uint8Array([0, 1, 255]));
  assert.deepEqual(binary, { encoding: 'base64', content: 'AAH/' });
  assert.equal(fileSize(binary), 3);
  assert.equal(fileSize({ encoding: 'text', content: 'héllo' }), 6);
});

