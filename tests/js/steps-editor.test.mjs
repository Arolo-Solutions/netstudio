import test from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const ed = require('../../static/js/steps-editor.js');

test('newStep gives each type its settings', () => {
  assert.deepEqual(ed.newStep('wait'), { type: 'wait', container: '', timeout: 120 });
  assert.equal(ed.newStep('foreach').each, 'routers');
  assert.equal(ed.newStep('exec').command, '');
  assert.throws(() => ed.newStep('sleep'));
});

test('parseSteps accepts a list or nothing, refuses the rest', () => {
  assert.deepEqual(ed.parseSteps(''), []);
  assert.deepEqual(ed.parseSteps('[{"type":"wait"}]'), [{ type: 'wait' }]);
  assert.equal(ed.parseSteps('{"type":"wait"}'), null);
  assert.equal(ed.parseSteps('[oops'), null);
});

test('move and moveTo reorder without touching the input', () => {
  const list = [1, 2, 3, 4];
  assert.deepEqual(ed.move(list, 1, -1), [2, 1, 3, 4]);
  assert.deepEqual(ed.move(list, 3, 1), [1, 2, 3, 4]);
  assert.deepEqual(ed.moveTo(list, 0, 2), [2, 3, 1, 4]);
  assert.deepEqual(ed.moveTo(list, 3, 0), [4, 1, 2, 3]);
  assert.deepEqual(ed.moveTo(list, 2, 2), [1, 2, 3, 4]);
  assert.deepEqual(ed.moveTo(list, 9, 0), [1, 2, 3, 4]);
  assert.deepEqual(list, [1, 2, 3, 4]);
});

test('parseAccept keeps what is typed, numbers as numbers: the live check says what is wrong', () => {
  assert.deepEqual(ed.parseAccept('409, 201 x 2.5 99 600'), [409, 201, 'x', 2.5, 99, 600]);
  assert.deepEqual(ed.parseAccept(''), []);
});

test('a command is the text the server gives each stored step', () => {
  assert.equal(ed.commandText({ type: 'exec', command: 'typed text', cmd: ['old'] }), 'typed text');
  assert.equal(ed.commandText({ type: 'exec', cmd: ['a'] }), '');
});

test('a step the server has not answered for shows the line the server gives its type', () => {
  const pending = { exec: { verb: 'EXEC', verb_class: 'RUN', label: '', detail: '', mono: false, chips: [], prompt: ' $', tabs: {} } };
  assert.equal(ed.pendingLine({ type: 'exec' }, pending), pending.exec);
  assert.equal(ed.pendingLine({ type: 'wait' }, pending).verb, '');
  assert.equal(ed.pendingLine({ type: 'wait' }).verb, '');
  assert.equal(ed.lineOf({ type: 'exec', command: 'new' }, new Map(), new WeakMap(), pending).verb, 'EXEC');
});

test('the runs the server folds stay on their steps while they are in a row', () => {
  const a = { n: 'a' }; const b = { n: 'b' }; const c = { n: 'c' }; const w = { n: 'w' };
  const inner = [a, b, c];
  const steps = [w, { type: 'foreach', steps: inner }];
  assert.equal(ed.listAt(steps, 'steps'), steps);
  assert.equal(ed.listAt(steps, 'steps[1].steps'), inner);
  assert.equal(ed.listAt(steps, 'steps[0].steps'), null);
  const line = { start: 0, end: 2, title: '3 × Model' };
  const store = ed.rememberFolds(steps, { steps: [], 'steps[1].steps': [line], 'steps[9].steps': [line] }, new WeakMap());
  assert.deepEqual(ed.runsOf(inner, store), [{ start: 0, end: 2, line }]);
  assert.deepEqual(ed.runsOf(steps, store), []);
  inner.unshift({ n: 'new' }); // a step added before: the run moves with its steps
  assert.deepEqual(ed.runsOf(inner, store).map((r) => [r.start, r.end]), [[1, 3]]);
  inner.splice(2, 1); // one of its steps removed: not folded until the server answers
  assert.deepEqual(ed.runsOf(inner, store), []);
});

test('a step is named by its place, as the server names it', () => {
  const x = {}; const y = {};
  const steps = [{}, { type: 'foreach', steps: [{}, x] }];
  assert.equal(ed.placeOf(steps, x), 'steps[1].steps[1]');
  assert.equal(ed.placeOf(steps, steps[1]), 'steps[1]');
  assert.equal(ed.placeOf(steps, y), '');
});

test('the lines of the server are kept for the text of each step, inner steps included', () => {
  const steps = [
    { type: 'http', method: 'GET', path: '/x' },
    { type: 'foreach', steps: [{ type: 'wait', container: 'c' }] },
  ];
  const lines = {
    'steps[0]': { verb: 'GET', verb_class: 'GET', label: '/x', detail: '', mono: true, chips: [] },
    'steps[1]': { verb: 'FOR EACH', verb_class: 'LOOP', label: 'For each router', detail: 'x', mono: false, chips: [] },
    'steps[1].steps[0]': { verb: 'WAIT', verb_class: 'WAIT', label: 'c', detail: '', mono: true, chips: [] },
  };
  const cache = ed.rememberLines(steps, lines, new Map());
  assert.equal(cache.size, 3);
  // A step moved, or a copy with the same text, takes the same line.
  assert.equal(ed.lineOf({ type: 'wait', container: 'c' }, cache).label, 'c');
  // A step being changed keeps the last line the server gave it, until the server answers.
  const last = new WeakMap();
  const step = steps[0];
  assert.equal(ed.lineOf(step, cache, last).label, '/x');
  step.path = '/y';
  assert.equal(ed.lineOf(step, cache, last).label, '/x');
  assert.equal(ed.lineOf({ type: 'http', method: 'GET', path: '/y' }, cache, last).label, '');
});

test('the sentence makes the JSON path, as in the examples of the wizard', () => {
  assert.equal(ed.pathFromWizard({ kind: 'object', list: '', field: 'id' }), '$.id');
  assert.equal(ed.pathFromWizard({ kind: 'object', list: '', field: 'key' }), '$.key');
  assert.equal(ed.pathFromWizard({ kind: 'match', list: 'items', matchField: 'hostname', matchValue: '${router:name}', field: 'id' }), '$.items[?hostname=${router:name}].id');
  assert.equal(ed.pathFromWizard({ kind: 'match', list: '', matchField: 'name', matchValue: 'demo_vpn-vrfs', field: 'id' }), '$[?name=demo_vpn-vrfs].id');
  assert.equal(ed.pathFromWizard({ kind: 'index', list: 'data.items', index: 0, field: 'k' }), '$.data.items[0].k');
  assert.equal(ed.pathFromWizard({ kind: 'index', list: '', index: '2', field: 'k' }), '$[2].k');
});

test('a stored path gives its sentence back, and the odd ones stay advanced', () => {
  for (const path of ['$.id', '$.key', '$.items[?hostname=${router:name}].id', '$[?name=demo_vpn-vrfs].id', '$.data.items[0].k', '$[2].k', '$.a.b.c']) {
    const w = ed.wizardFromPath(path);
    assert.ok(w, path);
    assert.equal(ed.pathFromWizard(w), path, 'round trip ' + path);
  }
  assert.deepEqual(ed.wizardFromPath('$.items[?name=x].id'), { kind: 'match', list: 'items', matchField: 'name', matchValue: 'x', index: 0, field: 'id' });
  for (const odd of ['stdout', '', '$', '$..x', '$.items[*].id', '$[?a=b][?c=d].id', 'items.id']) assert.equal(ed.wizardFromPath(odd), null, odd);
});

test('the import step sends one file with the content type the server gives it', () => {
  assert.deepEqual(ed.importStep('m.tar.gz', '/api/models/import?replace=true', 'application/gzip'),
    { type: 'http', method: 'POST', path: '/api/models/import?replace=true', file: 'm.tar.gz', content_type: 'application/gzip', name: 'Import m.tar.gz' });
  assert.equal(ed.importStep('x.json').path, '/');
  assert.equal('content_type' in ed.importStep('x.json'), false);
});

test('pack positions follow the order and the ticks', () => {
  const items = [{ id: 'a', checked: true }, { id: 'b', checked: false }, { id: 'c', checked: true }, { id: 'd', checked: true }];
  assert.deepEqual(ed.packPositions(items), { a: '1', b: '', c: '2', d: '3' });
  assert.deepEqual(ed.packPositions([]), {});
  assert.deepEqual(ed.packPositions([{ id: 'x', checked: false }]), { x: '' });
});

test('tidy drops empty optional settings and keeps the others', () => {
  const step = { type: 'http', path: '/x', name: '', body: '', accept: [], keep: [], file: 'f', example: '' };
  assert.deepEqual(ed.tidy(step), { type: 'http', path: '/x', file: 'f' });
  assert.deepEqual(ed.tidy({ type: 'wait', container: 'c', timeout: NaN }), { type: 'wait', container: 'c' });
  assert.deepEqual(ed.tidy({ type: 'exec', cmd: ['a'], allow_failure: false }), { type: 'exec', cmd: ['a'] });
});

test('a group is kept as it is, an empty one is dropped', () => {
  assert.deepEqual(ed.tidy({ type: 'wait', container: 'c', group: 'Start' }), { type: 'wait', container: 'c', group: 'Start' });
  assert.deepEqual(ed.tidy({ type: 'wait', container: 'c', group: '  ' }), { type: 'wait', container: 'c' });
  const steps = ed.parseSteps('[{"type": "http", "path": "/x", "group": "Models"}]');
  assert.equal(JSON.parse(JSON.stringify(steps.map(ed.tidy)))[0].group, 'Models');
});

test('the shipped sequences describe without error', () => {
  const shipped = [
    { type: 'wait', name: 'Collector is healthy', container: '${node:collector}', timeout: 180 },
    { type: 'exec', container: '${node:collector}', cmd: ['/app/prelude-collector', 'user', 'create', '-u', '${account:user}', '--keep-password'], allow_failure: true, skip_if_kept: 'token' },
    { type: 'foreach', each: 'routers', name: 'Routers', steps: [
      { type: 'http', method: 'POST', path: '/api/v1/devices', body: '{}', accept: [422], keep: [{ name: 'cs', from: '$[?name=${router:name}].id' }] },
    ] },
  ];
  assert.ok(ed.wizardFromPath(shipped[2].steps[0].keep[0].from));
});

test('empty lines at the end of a command are removed, those inside stay', () => {
  assert.equal(ed.trimCommand('tool user create \\\n  -u x\n\n\n'), 'tool user create \\\n  -u x');
  assert.equal(ed.trimCommand('a\n\nb\n  \n'), 'a\n\nb');
  assert.equal(ed.trimCommand('a   '), 'a');
  assert.equal(ed.trimCommand('\n\n'), '');
  assert.equal(ed.trimCommand(''), '');
  assert.equal(ed.trimCommand('a\r\nb\r\n\r\n'), 'a\nb');
});

test('the input of a command is as tall as its text, one row at least', () => {
  assert.equal(ed.rowsFor(''), 1);
  assert.equal(ed.rowsFor('one line'), 1);
  assert.equal(ed.rowsFor('a \\\n b'), 2);
  assert.equal(ed.rowsFor('a\nb\nc'), 3);
  assert.equal(ed.rowsFor('a\n'), 2, 'the line just started with Enter is there');
  assert.equal(ed.rowsFor('a\r\nb'), 2);
});

test('the stored text of a command never ends with empty lines', () => {
  const step = { type: 'exec', container: 'c', command: '\n\ntool user token \\\n -u x\n\n\n' };
  assert.equal(ed.commandText(step), '\n\ntool user token \\\n -u x');
});

test('a card is named by its place, as the live check of the server names it', () => {
  assert.equal(ed.stepPath('3'), 'steps[2]');
  assert.equal(ed.stepPath('2.1'), 'steps[1].steps[0]');
});
