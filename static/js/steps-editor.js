/* Steps editor (provisioning): the steps of a stack or a pack
   as a list of collapsed lines, one per step, read like requests (a coloured verb, the path or the
   command, the values it keeps). A click opens a step. An API request has tabs (Body,
   Authentication, Accepted status, Keep, Options); a command is written like in a terminal and cut
   into arguments by the server (no shell); "Keep" is a sentence that produces the JSON path; the
   file of a pack is picked in lists. The steps stay JSON in a hidden input of the form, saved and
   checked by the server on submit: a sequence written before this editor shows as it is.

   The server does the rest while it is edited (apps/catalog/views/steps_check.py, step_file.py):
   the problems of each step (live check), the types, methods and values to insert, the arguments
   of a command, the Pack and File lists with the content type, the files no step sends and the
   values panel of the stack page. The live check also says what the editor draws of the steps
   (steps_values.editor_state): the line of each step with the prompt of a command and the words
   on the tabs of a request, the runs folded into one line, the count of the toolbar, the values
   kept before each step. The editor keeps no copy of those rules. Read-only steps (a Git pack)
   are a Django template.

   The first part is pure functions (exported for `make js-test`); the second draws the page. */
(function (root) {
  'use strict';

  /* ---------- pure functions ---------- */

  function newStep(type) {
    if (type === 'wait') return { type: 'wait', container: '', timeout: 120 };
    if (type === 'exec') return { type: 'exec', container: '', cmd: [], command: '' };
    if (type === 'http') return { type: 'http', method: 'GET', path: '/' };
    if (type === 'foreach') return { type: 'foreach', each: 'routers', steps: [] };
    throw new Error('unknown step type ' + type);
  }

  function parseSteps(text) {
    if (!text || !String(text).trim()) return [];
    try {
      var value = JSON.parse(text);
      return Array.isArray(value) ? value : null;
    } catch (e) {
      return null;
    }
  }

  function move(list, index, delta) {
    var target = index + delta;
    if (target < 0 || target >= list.length) return list.slice();
    var copy = list.slice();
    var item = copy.splice(index, 1)[0];
    copy.splice(target, 0, item);
    return copy;
  }

  /* Move the item at `from` so it ends at `to` (drag and drop); returns a new list. */
  function moveTo(list, from, to) {
    if (from === to || from < 0 || from >= list.length) return list.slice();
    var copy = list.slice();
    var item = copy.splice(from, 1)[0];
    copy.splice(Math.max(0, Math.min(to, copy.length)), 0, item);
    return copy;
  }

  /* The statuses typed for `accept`, as the step stores them: a number stays a number, anything
     else is kept as typed, for the live check to say why it is not a status. */
  function parseAccept(text) {
    return String(text).split(/[\s,]+/).filter(Boolean).map(function (word) {
      return /^-?\d+(\.\d+)?$/.test(word) ? Number(word) : word;
    });
  }

  /* The command without the empty lines at its end (and the spaces ending its last line): what is
     saved and what the collapsed line and the preview show. Empty lines inside are kept. */
  function trimCommand(text) {
    var lines = String(text).replace(/\r\n?/g, '\n').split('\n');
    while (lines.length && lines[lines.length - 1].trim() === '') lines.pop();
    if (lines.length) lines[lines.length - 1] = lines[lines.length - 1].replace(/\s+$/, '');
    return lines.join('\n');
  }

  /* How many rows the input of a command needs: one per line, at least one, so it never shows an
     empty line it does not hold (a line typed with Enter at the end counts: the cursor is there). */
  function rowsFor(text) {
    return Math.max(1, String(text).replace(/\r\n?/g, '\n').split('\n').length);
  }

  /* The text of a command step: the server gives every stored step its text (for_editor). */
  function commandText(step) {
    return typeof step.command === 'string' ? trimCommand(step.command) : '';
  }

  /* ---- the collapsed line of a step ----
     The server writes it (apps/catalog/services/steps_readonly.py, step_lines): the page gives the
     lines of the steps it opens with, the live check those of the steps as they are edited. A
     line is kept for the text of its step, so a step moved keeps its line. Until the server has
     answered for a step being changed, its row keeps the last line it had; a step just added
     shows the line the server gives its type (`pending`, steps_values.catalog). */

  var EMPTY_LINE = { verb: '', verb_class: '', label: '', detail: '', mono: false, chips: [], prompt: '', tabs: {} };

  function pendingLine(step, pending) {
    return (pending && pending[step.type]) || EMPTY_LINE;
  }

  /* Keep the `lines` of the server (by the place of each step, steps[2].steps[0]) for the text of
     the step at that place in `steps`, the list it was given. */
  function rememberLines(steps, lines, cache) {
    (function walk(list, prefix) {
      (Array.isArray(list) ? list : []).forEach(function (s, i) {
        var path = prefix + '[' + i + ']';
        if (s && lines[path]) cache.set(JSON.stringify(s), lines[path]);
        if (s && s.type === 'foreach') walk(s.steps, path + '.steps');
      });
    })(steps, 'steps');
    return cache;
  }

  /* The line of `step`: the server's for its text; while it is being changed, the last line the
     server gave it (`last`: step -> line), so the row does not flicker as it is typed; for a
     step the server has not seen yet, the line of its type (`pending`). */
  function lineOf(step, cache, last, pending) {
    var line = cache.get(JSON.stringify(step));
    if (line && last) last.set(step, line);
    return line || (last && last.get(step)) || pendingLine(step, pending);
  }

  /* The list of steps at `prefix` in `steps`, as the server names it ("steps", "steps[2].steps"),
     or null when the list is not there any more. */
  function listAt(steps, prefix) {
    var list = steps;
    var re = /\[(\d+)\]\.steps/g;
    var m;
    while ((m = re.exec(prefix))) {
      var s = list[Number(m[1])];
      list = s && Array.isArray(s.steps) ? s.steps : null;
      if (!list) return null;
    }
    return list;
  }

  /* The runs the server folds (`folds`: prefix -> [{start, end, ...line}]), kept on the lists of
     `steps` as the steps they hold (`store`: list -> [{steps, line}]): a run stays folded while
     its steps are still in a row, whatever is added or moved around it, until the server
     answers again. */
  function rememberFolds(steps, folds, store) {
    Object.keys(folds || {}).forEach(function (prefix) {
      var list = listAt(steps, prefix);
      if (!list) return;
      store.set(list, folds[prefix].map(function (f) { return { steps: list.slice(f.start, f.end + 1), line: f }; }));
    });
    return store;
  }

  /* The runs of `list` still in a row: [{ start, end, line }]. */
  function runsOf(list, store) {
    return (store.get(list) || []).map(function (f) {
      var start = list.indexOf(f.steps[0]);
      var whole = start >= 0 && f.steps.every(function (s, k) { return list[start + k] === s; });
      return whole ? { start: start, end: start + f.steps.length - 1, line: f.line } : null;
    }).filter(Boolean);
  }

  /* The place of `step` in `steps`, as the server names it (steps[2].steps[0]), or ''. */
  function placeOf(steps, step) {
    var found = '';
    (function walk(list, prefix) {
      list.forEach(function (s, i) {
        if (found) return;
        var path = prefix + '[' + i + ']';
        if (s === step) { found = path; return; }
        if (s && Array.isArray(s.steps)) walk(s.steps, path + '.steps');
      });
    })(steps, 'steps');
    return found;
  }

  /* ---- "keep a value": a sentence that makes the JSON path ---- */

  /* wizard: { kind: 'object' | 'match' | 'index', list: 'items' ('' for the answer itself when it
     is a list), matchField, matchValue, index, field }. The path it makes is read only. */
  function pathFromWizard(w) {
    var list = w.list ? '.' + w.list : '';
    if (w.kind === 'object') return '$' + (w.list ? '.' + w.list : '') + '.' + w.field;
    if (w.kind === 'index') return '$' + list + '[' + (Number(w.index) || 0) + '].' + w.field;
    return '$' + list + '[?' + w.matchField + '=' + w.matchValue + '].' + w.field;
  }

  /* The wizard of a stored path, or null when the path does not fit the sentence (the editor
     then opens it in advanced mode). */
  function wizardFromPath(path) {
    var p = String(path || '');
    var m = /^\$((?:\.[A-Za-z0-9_-]+)*)\[\?([A-Za-z0-9_.-]+)=([^\]]*)\]\.([A-Za-z0-9_.-]+)$/.exec(p);
    if (m) return { kind: 'match', list: m[1].replace(/^\./, ''), matchField: m[2], matchValue: m[3], index: 0, field: m[4] };
    m = /^\$((?:\.[A-Za-z0-9_-]+)*)\[(\d+)\]\.([A-Za-z0-9_.-]+)$/.exec(p);
    if (m) return { kind: 'index', list: m[1].replace(/^\./, ''), matchField: '', matchValue: '', index: Number(m[2]), field: m[3] };
    m = /^\$((?:\.[A-Za-z0-9_-]+)*)\.([A-Za-z0-9_-]+)$/.exec(p);
    if (m) return { kind: 'object', list: m[1].replace(/^\./, ''), matchField: '', matchValue: '', index: 0, field: m[2] };
    return null;
  }

  /* The step that sends one file of a pack to the tool: a POST of the raw file, with the content
     type the server gives the file (step_text.content_type_for). */
  function importStep(fileName, path, contentType) {
    var step = { type: 'http', method: 'POST', path: path || '/', file: fileName, name: 'Import ' + fileName };
    if (contentType) step.content_type = contentType;
    return step;
  }

  /* The positions to post for the packs of the stack form: checked packs in their order, 1..n,
     the others empty (the server reads a number as "applied, at this place"). */
  function packPositions(items) {
    var out = {};
    var n = 0;
    items.forEach(function (it) { out[it.id] = it.checked ? String(++n) : ''; });
    return out;
  }

  function tidy(step) {
    ['name', 'skip_if_kept', 'file', 'field', 'content_type', 'auth', 'body', 'example'].forEach(function (k) {
      if (step[k] === '') delete step[k];
    });
    if (typeof step.group === 'string' && !step.group.trim()) delete step.group;
    if (step.accept && !step.accept.length) delete step.accept;
    if (step.keep && !step.keep.length) delete step.keep;
    if (step.timeout === 0 || step.timeout === null || Number.isNaN(step.timeout)) delete step.timeout;
    if (step.allow_failure === false) delete step.allow_failure;
    return step;
  }

  /* The place of the step numbered `number` ("3", "2.1") as the server names it: steps[2].steps[0]. */
  function stepPath(number) {
    return String(number).split('.').map(function (n) { return 'steps[' + (Number(n) - 1) + ']'; }).join('.');
  }

  var api = {
    newStep: newStep, parseSteps: parseSteps, move: move, moveTo: moveTo, parseAccept: parseAccept,
    commandText: commandText, trimCommand: trimCommand, rowsFor: rowsFor,
    pendingLine: pendingLine, rememberLines: rememberLines, lineOf: lineOf,
    listAt: listAt, rememberFolds: rememberFolds, runsOf: runsOf, placeOf: placeOf, pathFromWizard: pathFromWizard, wizardFromPath: wizardFromPath,
    importStep: importStep, packPositions: packPositions,
    tidy: tidy, stepPath: stepPath,
  };
  if (typeof module !== 'undefined' && module.exports) { module.exports = api; return; }
  if (typeof document === 'undefined') return;
  root.StepsEditorApi = api;

  /* ---------- the page ---------- */

  /* A DOM element: the shared helper of static/js/ns-utils.js (children as an array here). */
  var el = root.NS.el;

  function field(label, input, wide) {
    return el('label', { class: 'se-field' + (wide ? ' se-wide' : '') }, [el('span', { class: 'se-label', text: label }), input]);
  }

  function uid(prefix) { return prefix + Math.random().toString(36).slice(2, 8); }

  /* The API address typed in the stack form, shown before the path of a request. Empty on a pack. */
  function apiBase() {
    var base = document.getElementById('id_api_url');
    return base ? base.value.trim() : '';
  }

  function Editor(input) {
    var box = el('div', { class: 'se' });
    input.hidden = true;
    input.parentNode.insertBefore(box, input.nextSibling);
    var steps = parseSteps(input.value);
    var broken = steps === null;
    if (broken) steps = [];
    var openSet = new WeakSet();
    var foldOpen = new WeakSet(); // first step of a folded run -> shown one by one
    var tabOf = new WeakMap();
    var bodyModeOf = new WeakMap(); // step -> 'text' | 'file' (interface state, never saved)
    var packOf = new WeakMap(); // step -> the pack picked in the lists
    var advancedOf = new WeakMap(); // keep -> true when its path is shown as text
    var drag = null;
    var packData = [];
    var dataEl = input.dataset.stepsPacks ? document.getElementById(input.dataset.stepsPacks) : null;
    if (dataEl) { try { packData = JSON.parse(dataEl.textContent); } catch (e) { packData = []; } }
    var fileUrl = input.dataset.stepsFileUrl || '/packs/step-file';
    var argsUrl = input.dataset.stepsArgsUrl || '/packs/step-args';
    var keepUrl = input.dataset.stepsKeepUrl || '/packs/step-keep';
    /* What the server offers (steps_values.catalog): the step types, the methods, the member keys
       and the values to insert. The live check sends the members and values again. */
    var catalog = { types: [], inner_types: [], methods: [], members: [], values: [] };
    var catalogEl = input.dataset.stepsCatalog ? document.getElementById(input.dataset.stepsCatalog) : null;
    if (catalogEl) { try { catalog = JSON.parse(catalogEl.textContent); } catch (e) { /* keep the empty one */ } }
    /* The collapsed lines of the server, by the text of their step (rememberLines); the steps
       drawn in the list now, whose rows take the lines when they come. */
    var lineCache = rememberLines(steps, catalog.lines || {}, new Map());
    var lastLine = new WeakMap();
    var shown = [];
    /* What else the server says of the steps (steps_values.editor_state): the runs folded, the
       count of the toolbar, the values kept before each step and the names a step can skip on. */
    var foldStore = rememberFolds(steps, catalog.folds, new WeakMap());
    var state = { count_text: catalog.count_text || '', kept_before: catalog.kept_before || {}, kept: catalog.kept || [] };
    var countEl = null;
    function lineFor(step) { return lineOf(step, lineCache, lastLine, catalog.pending); }
    /* The live check: the server checks the posted form a moment after a change, as on save, and
       says the problems of each step by its place (views/steps_check.py). */
    var checkUrl = input.form ? input.dataset.stepsCheckUrl || '' : '';
    var problems = { steps: {}, general: [] };
    var checkRun = 0;
    var checkTimer = null;

    function packs() {
      return packData;
    }

    function save() {
      input.value = JSON.stringify(steps);
      input.dispatchEvent(new Event('change', { bubbles: true }));
    }

    function scheduleCheck(delay) {
      if (!checkUrl) return;
      clearTimeout(checkTimer);
      checkTimer = setTimeout(runCheck, delay === undefined ? 500 : delay);
    }

    function runCheck() {
      var run = ++checkRun;
      var posted = input.value;
      fetch(checkUrl, { method: 'POST', body: new FormData(input.form), credentials: 'same-origin', headers: { 'X-Requested-With': 'XMLHttpRequest' } })
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (answer) {
          if (!answer || run !== checkRun) return; // a later check is on its way
          problems = { steps: answer.steps || {}, general: answer.general || [] };
          if (answer.values) catalog.values = answer.values;
          if (answer.members) catalog.members = answer.members;
          var sent = parseSteps(posted) || [];
          rememberLines(sent, answer.lines || {}, lineCache);
          // The runs name places: they apply to the steps only if nothing moved since the post.
          if (JSON.stringify(sent) === JSON.stringify(steps)) rememberFolds(steps, answer.folds, foldStore);
          state = { count_text: answer.count_text || '', kept_before: answer.kept_before || {}, kept: answer.kept || [] };
          if (countEl) countEl.textContent = state.count_text;
          refreshRows();
          showProblems();
        })
        .catch(function () { /* offline: the save still checks */ });
    }

    /* The problems of the last check, on the cards they name (and above the list for the rest). */
    function showProblems() {
      box.querySelectorAll('.se-problems').forEach(function (n) { n.remove(); });
      box.querySelectorAll('.se-card--bad').forEach(function (n) { n.classList.remove('se-card--bad'); });
      box.querySelectorAll('[data-step-path]').forEach(function (cardEl) {
        var lines = problems.steps[cardEl.getAttribute('data-step-path')];
        if (!lines || !lines.length) return;
        cardEl.classList.add('se-card--bad');
        var list = el('ul', { class: 'se-problems', role: 'alert' }, lines.map(function (l) { return el('li', { text: l }); }));
        var row = cardEl.firstChild;
        cardEl.insertBefore(list, row ? row.nextSibling : null);
      });
      box.querySelectorAll('[data-step-paths]').forEach(function (fold) {
        var bad = fold.getAttribute('data-step-paths').split(' ').some(function (p) { return (problems.steps[p] || []).length; });
        if (bad) fold.classList.add('se-card--bad');
      });
      var listEl = box.querySelector('.se-list');
      if (problems.general.length && listEl) {
        box.insertBefore(el('ul', { class: 'se-problems se-problems--all', role: 'alert' }, problems.general.map(function (l) { return el('li', { text: l }); })), listEl);
      }
    }

    function bind(node, step, key, convert) {
      var update = function () {
        step[key] = convert ? convert(node.value) : node.value;
        tidy(step);
        save();
        refreshRow(step);
      };
      node.addEventListener('input', update);
      node.addEventListener('change', update);
      return node;
    }

    function textInput(step, key, placeholder, mono) {
      var i = el('input', { type: 'text', class: 'form-control' + (mono ? ' ns-mono' : ''), autocomplete: 'off', spellcheck: 'false', placeholder: placeholder || null });
      i.value = step[key] === undefined ? '' : step[key];
      return i;
    }

    function check(step, key, label, note) {
      var c = el('input', { type: 'checkbox', class: 'form-check-input' });
      c.checked = !!step[key];
      c.addEventListener('change', function () { step[key] = c.checked; tidy(step); save(); refreshRow(step); });
      return el('label', { class: 'se-check se-check--top' }, [c, el('span', {}, [label, note ? el('small', { class: 'se-note d-block', text: note }) : null])]);
    }

    /* ----- the values a step can use: one menu, grouped ----- */

    /* The groups of the menu, as the server sends them; the "kept" group takes the values the
       server says are kept before the place of `step`, and the fields of a router show inside a
       loop only. */
    function valueGroups(step, inLoop) {
      return catalog.values.filter(function (g) { return !g.loop || inLoop; }).map(function (g) {
        if (!g.kept) return g;
        var before = state.kept_before[placeOf(steps, step)] || [];
        return { name: g.name, items: before.length ? before : g.items };
      });
    }

    function insertAt(target, text) {
      var s = target.selectionStart || 0;
      var e = target.selectionEnd || 0;
      target.value = target.value.slice(0, s) + text + target.value.slice(e);
      target.selectionStart = target.selectionEnd = s + text.length;
      target.focus();
      target.dispatchEvent(new Event('input', { bubbles: true }));
    }

    /* "${ } Insert a value": a button and its menu, searchable, that types into `getTarget()`. */
    function insertButton(step, inLoop, getTarget, dark) {
      var wrap = el('span', { class: 'se-ins' });
      var b = el('button', { type: 'button', class: 'btn btn-sm se-ins-btn' + (dark ? ' se-ins-btn--dark' : ' btn-outline-secondary'), 'aria-haspopup': 'true', 'aria-expanded': 'false', text: '${ } Insert a value' });
      var menu = null;
      function close() { if (menu) { menu.remove(); menu = null; b.setAttribute('aria-expanded', 'false'); document.removeEventListener('mousedown', outside, true); } }
      function outside(e) { if (menu && !wrap.contains(e.target)) close(); }
      b.addEventListener('click', function () {
        if (menu) { close(); return; }
        var search = el('input', { type: 'search', class: 'form-control form-control-sm', placeholder: 'Search a value', 'aria-label': 'Search a value', autocomplete: 'off' });
        var list = el('div', { class: 'se-pop-list' });
        function draw() {
          list.textContent = '';
          var q = search.value.trim().toLowerCase();
          valueGroups(step, inLoop).forEach(function (g) {
            var items = g.items.filter(function (it) { return !q || (it[0] + ' ' + it[1]).toLowerCase().indexOf(q) >= 0; });
            if (!items.length) return;
            list.appendChild(el('div', { class: 'se-pop-h', text: g.name }));
            items.forEach(function (it) {
              var o = el('button', { type: 'button', class: 'se-pop-i' }, [el('span', { class: 'ns-mono', text: it[0] }), el('small', { text: it[1] })]);
              o.addEventListener('click', function () { var t = getTarget(); close(); if (t) insertAt(t, it[0]); });
              list.appendChild(o);
            });
          });
        }
        search.addEventListener('input', draw);
        draw();
        menu = el('div', { class: 'se-pop', role: 'dialog', 'aria-label': 'Values' }, [search, list]);
        menu.addEventListener('keydown', function (e) { if (e.key === 'Escape') { e.stopPropagation(); close(); b.focus(); } });
        wrap.appendChild(menu);
        b.setAttribute('aria-expanded', 'true');
        document.addEventListener('mousedown', outside, true);
        search.focus();
      });
      wrap.appendChild(b);
      return wrap;
    }

    /* ----- the collapsed line ----- */

    var rows = new WeakMap(); // step -> its line, updated in place (an input in it keeps the focus)

    function rowOf(step, list, number) {
      var h = lineFor(step);
      var open = openSet.has(step);
      var grip = el('span', { class: 'se-grip', draggable: 'true', title: 'Drag to move', 'aria-label': 'Move the step', text: '⋮⋮' });
      var verb = el('span', { class: 'se-verb se-verb--' + h.verb_class, text: h.verb });
      var title, group = null;
      if (open) {
        title = el('input', { type: 'text', class: 'form-control se-name', placeholder: h.label || 'Label of the step, shown in the journal', 'aria-label': 'Label of the step, shown in the journal', autocomplete: 'off' });
        title.value = step.name || '';
        title.addEventListener('click', function (e) { e.stopPropagation(); });
        title.addEventListener('keydown', function (e) { e.stopPropagation(); });
        bind(title, step, 'name');
        // `group`: a name for display only; steps in a row with the same one show as one line.
        group = el('input', { type: 'text', class: 'form-control se-name', placeholder: 'Group (optional): steps in a row with the same group show as one line', 'aria-label': 'Group of the step, for display only', autocomplete: 'off', maxlength: '60' });
        group.value = step.group || '';
        group.addEventListener('click', function (e) { e.stopPropagation(); });
        group.addEventListener('keydown', function (e) { e.stopPropagation(); });
        bind(group, step, 'group');
      } else {
        title = el('span', { class: 'se-ttl' + (h.mono ? ' ns-mono' : ''), text: h.label });
      }
      var sub = el('span', { class: 'se-sub', text: h.detail });
      var kept = el('span', { class: 'se-kept' });
      var line = el('div', { class: 'se-row', role: 'button', tabindex: '0', 'aria-expanded': open ? 'true' : 'false' }, [
        grip, el('span', { class: 'se-idx', text: number }), verb,
        el('span', { class: 'se-main' }, group ? [title, group, sub] : [title, sub]), kept, el('span', { class: 'se-chev', 'aria-hidden': 'true', text: open ? '▾' : '▸' })]);
      line._parts = { verb: verb, title: title, sub: sub, kept: kept };
      fillRow(step, line);
      function toggle(e) {
        if (e && e.target === grip) return;
        if (openSet.has(step)) openSet.delete(step); else openSet.add(step);
        render();
      }
      line.addEventListener('click', toggle);
      line.addEventListener('keydown', function (e) { if (e.target === line && (e.key === 'Enter' || e.key === ' ')) { e.preventDefault(); toggle(e); } });
      grip.addEventListener('dragstart', function (e) {
        drag = { list: list, from: list.indexOf(step) };
        e.dataTransfer.effectAllowed = 'move';
        try { e.dataTransfer.setData('text/plain', String(drag.from)); } catch (x) { /* some browsers */ }
      });
      grip.addEventListener('dragend', function () { drag = null; box.querySelectorAll('.se-drop').forEach(function (n) { n.classList.remove('se-drop'); }); });
      rows.set(step, line);
      shown.push(step);
      return line;
    }

    var prompts = new WeakMap(); // step -> the prompt of its terminal (a command)
    var tabCounts = new WeakMap(); // step -> the count of each tab of a request, by tab

    function fillRow(step, line) {
      var p = line._parts;
      var h = lineFor(step);
      p.verb.className = 'se-verb se-verb--' + h.verb_class;
      p.verb.textContent = h.verb;
      if (p.title.tagName !== 'INPUT') { p.title.textContent = h.label; p.title.classList.toggle('ns-mono', h.mono); }
      else p.title.placeholder = h.detail || h.label || 'Label of the step, shown in the journal';
      p.sub.textContent = p.title.tagName === 'INPUT' ? '' : h.detail;
      p.sub.hidden = !p.sub.textContent;
      p.kept.textContent = '';
      h.chips.forEach(function (c) { p.kept.appendChild(el('span', { class: 'se-chip se-chip--' + c.kind, text: c.text })); });
      fillOpen(step, h);
    }

    /* The parts of an open step that the server words too: the prompt, the counts of the tabs. */
    function fillOpen(step, h) {
      var prompt = prompts.get(step);
      if (prompt) prompt.textContent = h.prompt || '';
      var counts = tabCounts.get(step);
      if (!counts) return;
      Object.keys(counts).forEach(function (name) {
        var text = (h.tabs || {})[name] || '';
        counts[name].textContent = text;
        counts[name].hidden = !text;
        counts[name].classList.toggle('se-cnt--keep', name === 'keep' && text !== '' && text !== '0');
      });
    }

    function refreshRow(step) {
      var line = rows.get(step);
      if (line && line.isConnected) fillRow(step, line);
    }

    /* The lines of the server came: every row drawn takes its own (an input in it keeps the focus). */
    function refreshRows() {
      shown.forEach(refreshRow);
    }

    /* ----- one card ----- */

    function card(list, step, inLoop, number) {
      var wrap = el('div', { class: 'se-card' + (openSet.has(step) ? ' se-open' : ''), 'data-step-type': step.type, 'data-step-path': stepPath(number) });
      wrap.appendChild(rowOf(step, list, number));
      wrap.addEventListener('dragover', function (e) {
        if (drag && drag.list === list) { e.preventDefault(); wrap.classList.add('se-drop'); }
      });
      wrap.addEventListener('dragleave', function () { wrap.classList.remove('se-drop'); });
      wrap.addEventListener('drop', function (e) {
        if (!drag || drag.list !== list) return;
        e.preventDefault();
        e.stopPropagation();
        var moved = moveTo(list, drag.from, list.indexOf(step));
        list.splice.apply(list, [0, list.length].concat(moved));
        drag = null;
        save();
        render();
      });
      if (openSet.has(step)) {
        if (step.type === 'foreach') wrap.appendChild(loopBody(list, step, number));
        else {
          var body = step.type === 'http' ? httpBody(step, inLoop) : step.type === 'exec' ? execBody(step, inLoop) : waitBody(step, inLoop);
          wrap.appendChild(el('div', { class: 'se-req' }, [body]));
          wrap.appendChild(tools(list, step));
        }
      }
      return wrap;
    }

    function tools(list, step) {
      function btn(label, text, fn, disabled, cls) {
        var b = el('button', { type: 'button', class: 'btn btn-sm ' + (cls || 'btn-outline-secondary'), 'aria-label': label, title: label, text: text });
        if (disabled) b.disabled = true;
        b.addEventListener('click', fn);
        return b;
      }
      var i = list.indexOf(step);
      return el('div', { class: 'se-tools' }, [
        btn('Move up', '↑ Up', function () { list.splice.apply(list, [0, list.length].concat(move(list, i, -1))); save(); render(); }, i === 0),
        btn('Move down', '↓ Down', function () { list.splice.apply(list, [0, list.length].concat(move(list, i, 1))); save(); render(); }, i === list.length - 1),
        btn('Duplicate the step', 'Duplicate', function () { var copy = JSON.parse(JSON.stringify(step)); list.splice(i + 1, 0, copy); openSet.delete(step); openSet.add(copy); save(); render(); }),
        el('span', { class: 'se-spacer' }),
        btn('Remove the step', 'Remove the step', function () { list.splice(i, 1); save(); render(); }, false, 'btn-ghost ct-danger')]);
    }

    /* "When it runs again": skip when a value is kept, go on after a failure. */
    function againBlock(step, failureNote) {
      var id = uid('se-kept-');
      var skip = el('input', { type: 'text', class: 'form-control ns-mono', list: id, placeholder: 'never skip', 'aria-label': 'Skip if this value is already kept', autocomplete: 'off' });
      skip.value = step.skip_if_kept || '';
      bind(skip, step, 'skip_if_kept');
      var dl = el('datalist', { id: id }, state.kept.map(function (k) { return el('option', { value: k[0], text: k[1] }); }));
      return el('div', { class: 'se-block' }, [
        el('h4', { class: 'se-h', text: 'When it runs again' }),
        field('Skip if this value is already kept', el('span', { class: 'se-dl' }, [skip, dl]), true),
        check(step, 'allow_failure', 'A failure does not stop the sequence', failureNote)]);
    }

    function containerInput(step, cls, label) {
      var id = uid('se-ct-');
      var i = el('input', { type: 'text', class: cls, list: id, 'aria-label': label || 'Container', autocomplete: 'off', spellcheck: 'false', placeholder: '${node:app}' });
      i.value = step.container || '';
      bind(i, step, 'container');
      var dl = el('datalist', { id: id }, catalog.members.map(function (m) { return el('option', { value: '${node:' + m + '}', text: m }); }));
      return el('span', { class: 'se-dl' }, [i, dl]);
    }

    /* ----- wait ----- */

    function waitBody(step) {
      var grid = el('div', { class: 'se-grid' });
      grid.appendChild(field('Container', containerInput(step, 'form-control ns-mono')));
      grid.appendChild(field('Timeout (seconds)', bind(textInput(step, 'timeout', '120'), step, 'timeout', function (v) { return parseInt(v, 10); })));
      return el('div', { class: 'se-cols' }, [
        el('div', { class: 'se-col-main' }, [grid, el('p', { class: 'se-note', text: 'Waits until the container is healthy (or running, when its image has no health check).' })]),
        el('div', { class: 'se-col-side' }, [againBlock(step)])]);
    }

    /* ----- a command, like in a terminal ----- */

    function execBody(step, inLoop) {
      var area = el('textarea', { class: 'se-term-input', rows: '1', spellcheck: 'false', 'aria-label': 'Command', placeholder: 'tool user create -u name -p ${secret:password}' });
      area.value = commandText(step);
      function fit() {
        area.rows = rowsFor(area.value);
        area.style.height = 'auto';
        if (area.scrollHeight > 0) area.style.height = area.scrollHeight + 'px';
      }
      /* The arguments under the text are cut by the server (pack/partials/step_args.html), a
         moment after the last key: the editor only asks and shows the answer. */
      var foot = el('div', { class: 'se-term-foot' });
      var argsTimer = null;
      function showArgs(delay) {
        clearTimeout(argsTimer);
        argsTimer = setTimeout(function () {
          if (!foot.isConnected || !window.htmx) return;
          window.htmx.ajax('POST', argsUrl, { target: foot, swap: 'innerHTML', values: { command: trimCommand(area.value) } });
        }, delay);
      }
      area.addEventListener('input', function () {
        fit();
        step.command = trimCommand(area.value);
        delete step.cmd; // the server cuts the text into arguments
        showArgs(200);
        save();
        refreshRow(step);
      });
      showArgs(0);
      fit();
      setTimeout(fit, 0);
      // The prompt names the container as the server reads it; it follows the live check.
      var prompt = el('span', { class: 'se-term-prompt', text: lineFor(step).prompt || '' });
      prompts.set(step, prompt);
      var host = containerInput(step, 'se-host', 'Container');
      var term = el('div', { class: 'se-term' }, [
        el('div', { class: 'se-term-bar' }, [el('span', { class: 'se-term-dim', text: 'Run in' }), host, el('span', { class: 'se-spacer' }), insertButton(step, inLoop, function () { return area; }, true)]),
        el('div', { class: 'se-term-body' }, [prompt, area]),
        foot]);
      return el('div', { class: 'se-cols' }, [
        el('div', { class: 'se-col-main' }, [term, el('p', { class: 'se-note', text: 'End a line with \\ to go on, as in a shell. Quotes group words; no pipe, no redirection: what you type is what the container gets.' })]),
        el('div', { class: 'se-col-side' }, [execKeep(step), againBlock(step, 'For a command that fails when its object is already there.')])]);
    }

    function execKeep(step) {
      var keepOut = (step.keep && step.keep[0]) || null;
      var from = keepOut ? keepOut.from : '';
      var wrap = el('div', { class: 'se-block' }, [el('h4', { class: 'se-h', text: 'Keep' })]);
      var seg = el('div', { class: 'se-seg', role: 'radiogroup', 'aria-label': 'What to keep' }, [['', 'Nothing'], ['stdout', 'The output'], ['stderr', 'The error output']].map(function (o) {
        var b = el('button', { type: 'button', class: 'se-seg-btn' + (from === o[0] ? ' on' : ''), role: 'radio', 'aria-checked': from === o[0] ? 'true' : 'false', text: o[1] });
        b.addEventListener('click', function () {
          if (!o[0]) delete step.keep;
          else step.keep = [{ name: (keepOut && keepOut.name) || '', from: o[0] }].map(function (k) { if (keepOut && keepOut.secret) k.secret = true; return k; });
          tidy(step);
          save();
          refreshRow(step);
          render();
        });
        return b;
      }));
      wrap.appendChild(seg);
      if (!from) {
        wrap.appendChild(el('p', { class: 'se-note', text: 'Keep the output to read it later as ${capture:name}.' }));
        return wrap;
      }
      var nameIn = el('input', { type: 'text', class: 'form-control ns-mono', placeholder: 'name', 'aria-label': 'Name of the kept value', autocomplete: 'off' });
      nameIn.value = keepOut.name || '';
      var secret = el('input', { type: 'checkbox', class: 'form-check-input' });
      secret.checked = !!keepOut.secret;
      function commit() {
        step.keep = [{ name: nameIn.value, from: from }];
        if (secret.checked) step.keep[0].secret = true;
        save();
        refreshRow(step);
      }
      nameIn.addEventListener('input', commit);
      secret.addEventListener('change', commit);
      wrap.appendChild(el('div', { class: 'se-sentence' }, [el('span', { text: 'as' }), nameIn, el('label', { class: 'se-check' }, [secret, el('span', { text: 'secret' })])]));
      wrap.appendChild(el('p', { class: 'se-note', text: 'A secret is masked in every log and never shown.' }));
      return wrap;
    }

    /* ----- an API request ----- */

    function httpBody(step, inLoop) {
      var tab = tabOf.get(step) || 'body';
      var method = el('select', { class: 'form-select se-method', 'aria-label': 'Method' });
      catalog.methods.forEach(function (m) { method.appendChild(el('option', { value: m, text: m })); });
      method.value = String(step.method || 'GET').toUpperCase();
      bind(method, step, 'method');
      var path = textInput(step, 'path', '/api/v1/…', true);
      path.setAttribute('aria-label', 'Path');
      bind(path, step, 'path');
      var base = apiBase();
      var urlbar = el('div', { class: 'se-urlbar' }, [method, el('div', { class: 'se-url' }, [el('span', { class: 'se-base', title: 'The API address of the stack', text: base || '{API address}' }), path])]);
      // The words on the tabs come from the server (steps_readonly._tabs), with the line.
      var names = [['body', 'Body'], ['auth', 'Authentication'], ['accept', 'Accepted'], ['keep', 'Keep'], ['options', 'Options']];
      var counts = {};
      var tabs = el('div', { class: 'tabs se-tabs', role: 'tablist', 'aria-label': 'Parts of the request' }, names.map(function (n) {
        var on = tab === n[0];
        counts[n[0]] = el('span', { class: 'se-cnt' });
        var t = el('button', { type: 'button', role: 'tab', 'aria-selected': on ? 'true' : 'false', class: 'tab' + (on ? ' active' : ''), 'data-tab': n[0] }, [n[1], counts[n[0]]]);
        t.addEventListener('click', function () { tabOf.set(step, n[0]); render(); });
        return t;
      }));
      tabCounts.set(step, counts);
      fillOpen(step, lineFor(step));
      var panel = tab === 'body' ? bodyPanel(step, inLoop) : tab === 'auth' ? authPanel(step) : tab === 'accept' ? acceptPanel(step) : tab === 'keep' ? keepPanel(step) : againBlock(step, 'Nothing is kept from a failed call.');
      return el('div', { class: 'se-panel' }, [urlbar, tabs, el('div', { class: 'se-panel' }, [panel])]);
    }

    function bodyPanel(step, inLoop) {
      var mode = bodyModeOf.get(step) || (step.file ? 'file' : 'text');
      var seg = el('div', { class: 'se-seg' }, [['text', 'Text'], ['file', 'File of a pack']].map(function (m) {
        var b = el('button', { type: 'button', class: 'se-seg-btn' + (mode === m[0] ? ' on' : ''), text: m[1], 'data-body-mode': m[0] });
        b.addEventListener('click', function () {
          bodyModeOf.set(step, m[0]);
          if (m[0] === 'text') { delete step.file; delete step.content_type; delete step.field; }
          else delete step.body;
          tidy(step);
          save();
          refreshRow(step);
          render();
        });
        return b;
      }));
      if (mode === 'text') {
        var area = el('textarea', { class: 'se-code', rows: '8', spellcheck: 'false', 'aria-label': 'Body', placeholder: '{\n  "name": "${lab}"\n}' });
        area.value = step.body || '';
        bind(area, step, 'body');
        return el('div', { class: 'se-panel' }, [el('div', { class: 'se-toolbar' }, [seg, el('span', { class: 'se-spacer' }), insertButton(step, inLoop, function () { return area; })]), area]);
      }
      // The Pack and File lists come from the server (pack/partials/step_file.html): the packs
      // offered, the one picked, its files. Picking a pack swaps them again (htmx).
      var query = new URLSearchParams({
        packs: packs().map(function (p) { return String(p.id); }).join(','),
        pack: packOf.get(step) || '',
        file: step.file || '',
        content_type: step.content_type || '',
      });
      var pick = el('div', { class: 'se-file-pick', 'hx-get': fileUrl + '?' + query.toString(), 'hx-trigger': 'load', 'hx-swap': 'innerHTML' });
      pick.addEventListener('change', function (event) {
        var target = event.target;
        if (target.name === 'pack') { packOf.set(step, target.value); return; }
        if (target.name !== 'file') return;
        step.file = target.value;
        var picked = target.selectedOptions && target.selectedOptions[0];
        delete step.content_type;
        if (step.file) {
          if (picked && picked.dataset.contentType) step.content_type = picked.dataset.contentType;
          delete step.body;
        }
        tidy(step);
        save();
        render();
      });
      // htmx sets the block up once it is in the page (it asks the server for the lists).
      setTimeout(function () { if (pick.isConnected && window.htmx) window.htmx.process(pick); }, 0);
      // The block shows the content type too: the server gives each file its own.
      var grid = el('div', { class: 'se-grid' }, [pick]);
      var formField = textInput(step, 'field', 'send as a form field (optional)', true);
      bind(formField, step, 'field');
      return el('div', { class: 'se-panel' }, [seg, grid, field('Form field (multipart), if the tool wants one', formField, true)]);
    }

    /* The choice of the list is the server's word for the step (tabs.auth), or the one just
       picked, until the server answers (`authModeOf`, interface state). */
    var authModeOf = new WeakMap();

    function authPanel(step) {
      var mode = authModeOf.get(step) || (lineFor(step).tabs || {}).auth || 'sequence';
      var wrap = el('div', { class: 'se-panel' });
      var sel = el('select', { class: 'form-select', 'aria-label': 'Authentication' });
      [['sequence', 'The header of the stack (Connection to the tool)'], ['none', 'None on this call'], ['custom', 'Another header value'], ['basic', 'Basic (user and password)']].forEach(function (o) { sel.appendChild(el('option', { value: o[0], text: o[1] })); });
      sel.value = mode;
      var detail = el('div', { class: 'se-grid' });
      function draw() {
        detail.textContent = '';
        if (sel.value === 'custom') {
          var v = textInput(step, 'auth', 'Bearer ${capture:token}', true);
          if (step.auth === 'none') v.value = '';
          bind(v, step, 'auth');
          detail.appendChild(field('Header value', v, true));
        } else if (sel.value === 'basic') {
          step.basic = step.basic || { user: '', password: '' };
          var u = el('input', { type: 'text', class: 'form-control ns-mono', placeholder: '${account:user}', 'aria-label': 'User' });
          var p = el('input', { type: 'text', class: 'form-control ns-mono', placeholder: '${account:password}', 'aria-label': 'Password' });
          u.value = step.basic.user; p.value = step.basic.password;
          var sync = function () { step.basic = { user: u.value, password: p.value }; save(); };
          u.addEventListener('input', sync); p.addEventListener('input', sync);
          detail.appendChild(field('User', u));
          detail.appendChild(field('Password', p));
        }
      }
      sel.addEventListener('change', function () {
        authModeOf.set(step, sel.value);
        if (sel.value === 'sequence') { delete step.auth; delete step.basic; }
        else if (sel.value === 'none') { step.auth = 'none'; delete step.basic; }
        else if (sel.value === 'custom') { delete step.basic; if (step.auth === 'none') step.auth = ''; }
        else { delete step.auth; step.basic = step.basic || { user: '', password: '' }; }
        tidy(step);
        save();
        refreshRow(step);
        draw();
      });
      draw();
      wrap.appendChild(field('Authentication of this call', sel, true));
      wrap.appendChild(detail);
      return wrap;
    }

    function acceptPanel(step) {
      var i = el('input', { type: 'text', class: 'form-control ns-mono', placeholder: '409, 422', autocomplete: 'off', 'aria-label': 'Accepted statuses' });
      i.value = (step.accept || []).join(', ');
      bind(i, step, 'accept', parseAccept);
      return el('div', { class: 'se-panel' }, [field('Statuses accepted besides 2xx', i, true),
        el('p', { class: 'se-note', text: 'A tool answers 409, 400 or 422 when an object is already there: list that status to make the step safe to run again.' })]);
    }

    /* ----- keep a value: a sentence on the left, the example answer and what it gives on the right ----- */

    /* What each kept value gives on the example, and the lists the example fills for the
       sentence, come from the server (pack/partials/step_keep.html: the path read with the rule
       the daemon runs), a moment after each change of the tab. Its datalists are named after
       `prefix`; the inputs of the sentence name them. */
    function keepPanel(step) {
      var exampleArea = el('textarea', { class: 'se-code', rows: '9', spellcheck: 'false', placeholder: '{ "items": [ { "id": 41, "hostname": "pe1" } ] }', 'aria-label': 'Example answer' });
      exampleArea.value = step.example || '';
      var rowsBox = el('div', { class: 'se-keeps' });
      var results = el('div', { class: 'se-results' });
      var prefix = uid('se-keep-');
      var tryTimer = null;
      function tryKeeps(delay) {
        clearTimeout(tryTimer);
        tryTimer = setTimeout(function () {
          if (!results.isConnected || !window.htmx) return;
          window.htmx.ajax('POST', keepUrl, { target: results, swap: 'innerHTML', values: { example: exampleArea.value, keep: JSON.stringify(step.keep || []), prefix: prefix } });
        }, delay);
      }
      function draw() {
        rowsBox.textContent = '';
        (step.keep || []).forEach(function (k, i) { rowsBox.appendChild(keepRow(step, k, i, prefix, draw)); });
        tryKeeps(150);
      }
      exampleArea.addEventListener('input', function () { step.example = exampleArea.value; tidy(step); save(); tryKeeps(300); });
      rowsBox.addEventListener('input', function () { tryKeeps(300); });
      var add = el('button', { type: 'button', class: 'btn btn-outline-secondary btn-sm se-add-dashed', text: '+ Keep a value', 'data-action': 'keep-add' });
      add.addEventListener('click', function () {
        step.keep = (step.keep || []).concat([{ name: '', from: '$.id' }]);
        save();
        refreshRow(step);
        draw();
      });
      draw();
      tryKeeps(0);
      return el('div', { class: 'se-cols' }, [
        el('div', { class: 'se-col-main' }, [el('p', { class: 'se-note', text: 'Keep a value of the answer under a name; later steps read it as ${capture:name}. No match: the step fails and says what it looked for.' }), rowsBox, add]),
        el('div', { class: 'se-col-side se-col-wide' }, [field('Example answer (optional: fills the lists with the real names and tries the sentence)', exampleArea, true), results])]);
    }

    /* An input of the sentence offering the datalist `listId` (from the server, see keepPanel). */
    function listInput(value, listId, label) {
      var i = el('input', { type: 'text', class: 'form-control ns-mono', list: listId, autocomplete: 'off', 'aria-label': label });
      i.value = value;
      return el('span', { class: 'se-dl' }, [i]);
    }

    function keepRow(step, keep, index, prefix, redraw) {
      var wrap = el('div', { class: 'se-keep' });
      var wiz = wizardFromPath(keep.from);
      var advanced = keep.from === 'stdout' || keep.from === 'stderr' ? false : !wiz;
      var mode = advancedOf.has(keep) ? advancedOf.get(keep) : advanced;
      var name = el('input', { type: 'text', class: 'form-control ns-mono', placeholder: 'name', 'aria-label': 'Name of the kept value', autocomplete: 'off' });
      name.value = keep.name || '';
      var secret = el('input', { type: 'checkbox', class: 'form-check-input' });
      secret.checked = !!keep.secret;
      var remove = el('button', { type: 'button', class: 'btn btn-ghost btn-sm ct-danger', text: 'Remove', 'aria-label': 'Remove the value' });
      var switchMode = el('button', { type: 'button', class: 'btn btn-ghost btn-sm', text: mode ? 'Use the sentence' : 'Write the path by hand' });
      switchMode.addEventListener('click', function () { advancedOf.set(keep, !mode); redraw(); });
      function commit() {
        keep.name = name.value;
        if (secret.checked) keep.secret = true; else delete keep.secret;
        save();
        refreshRow(step);
      }
      name.addEventListener('input', function () { commit(); });
      name.addEventListener('change', redraw);
      secret.addEventListener('change', function () { commit(); redraw(); });
      remove.addEventListener('click', function () { step.keep.splice(index, 1); tidy(step); save(); refreshRow(step); redraw(); });
      if (mode) {
        var raw = el('input', { type: 'text', class: 'form-control ns-mono', 'aria-label': 'JSON path', placeholder: '$.items[?name=x].id', autocomplete: 'off' });
        raw.value = keep.from === 'stdout' || keep.from === 'stderr' ? '' : keep.from;
        raw.addEventListener('input', function () { keep.from = raw.value; commit(); });
        raw.addEventListener('change', redraw);
        wrap.appendChild(el('div', { class: 'se-sentence' }, [el('span', { text: 'Path' }), raw]));
      } else {
        var w = wiz || { kind: 'object', list: '', matchField: '', matchValue: '', index: 0, field: 'id' };
        var kind = el('select', { class: 'form-select', 'aria-label': 'Where' });
        [['match', 'In the list'], ['index', 'In the list, by number'], ['object', 'In the answer']].forEach(function (o) { kind.appendChild(el('option', { value: o[0], text: o[1] })); });
        kind.value = w.kind;
        var list = listInput(w.list, prefix + (w.kind === 'object' ? '-objects' : '-lists'), w.kind === 'object' ? 'Under' : 'List');
        var matchField = listInput(w.matchField, prefix + '-fields-' + w.list, 'Field to match');
        var matchValue = el('input', { type: 'text', class: 'form-control ns-mono', placeholder: '${router:name}', 'aria-label': 'Value to match', autocomplete: 'off' });
        matchValue.value = w.matchValue;
        var indexIn = el('input', { type: 'number', class: 'form-control', min: '0', 'aria-label': 'Item number' });
        indexIn.value = String(w.index);
        var fieldIn = listInput(w.field, prefix + (w.kind === 'object' ? '-ofields-' : '-fields-') + w.list, 'Field to keep');
        var result = el('code', { class: 'se-result', text: '' });
        var sync = function () {
          var s = { kind: kind.value, list: list.firstChild.value.trim(), matchField: matchField.firstChild.value.trim(), matchValue: matchValue.value, index: indexIn.value, field: fieldIn.firstChild.value.trim() };
          if (s.field) { keep.from = pathFromWizard(s); result.textContent = keep.from; commit(); } else result.textContent = '';
        };
        [list.firstChild, matchField.firstChild, matchValue, indexIn, fieldIn.firstChild].forEach(function (n) { n.addEventListener('input', sync); n.addEventListener('change', function () { sync(); redraw(); }); });
        kind.addEventListener('change', function () { sync(); advancedOf.set(keep, false); redraw(); });
        var line1 = el('div', { class: 'se-sentence' }, [kind, w.kind === 'object' ? el('span', { text: 'under' }) : null, list, w.kind === 'object' ? el('span', { class: 'se-note', text: '(empty: the answer itself)' }) : null]);
        wrap.appendChild(line1);
        if (w.kind === 'match') wrap.appendChild(el('div', { class: 'se-sentence' }, [el('span', { text: 'take the item whose' }), matchField, el('span', { text: 'is' }), matchValue]));
        if (w.kind === 'index') wrap.appendChild(el('div', { class: 'se-sentence' }, [el('span', { text: 'take the item number' }), indexIn, el('span', { class: 'se-note', text: '(the first is 0)' })]));
        wrap.appendChild(el('div', { class: 'se-sentence' }, [el('span', { text: w.kind === 'object' ? 'and keep the field' : 'and keep its' }), fieldIn]));
        result.textContent = keep.from && keep.from !== 'stdout' && keep.from !== 'stderr' ? keep.from : '';
      }
      wrap.appendChild(el('div', { class: 'se-sentence' }, [el('span', { text: 'as' }), name, el('label', { class: 'se-check' }, [secret, el('span', { text: 'secret' })]), el('span', { class: 'se-spacer' }), switchMode, remove]));
      if (!mode) {
        wrap.appendChild(el('div', { class: 'se-result-line' }, [
          el('span', { class: 'se-note', text: 'Later steps read' }),
          el('span', { class: 'se-chip se-chip--' + (keep.secret ? 'secret' : 'keep'), text: '${capture:' + (keep.name || 'name') + '}' }),
          el('span', { class: 'se-note', text: '· path' }), result]));
      }
      return wrap;
    }

    /* ----- a loop ----- */

    function loopBody(list, step, number) {
      step.steps = step.steps || [];
      var inner = el('div', { class: 'se-children' });
      drawList(inner, step.steps, true, number + '.');
      inner.appendChild(adder(step.steps, catalog.inner_types, 'Step in the loop:'));
      return el('div', {}, [
        el('p', { class: 'se-note se-loop-note', text: 'Runs the steps below once for each router of the lab, in order. They read ${router:name}, ${router:mgmt_ip}, ${router:username}, ${router:password}, ${router:netos}.' }),
        inner, tools(list, step)]);
    }

    function adder(list, types, label) {
      return el('div', { class: 'se-add' }, [el('span', { class: 'se-note', text: label || 'Add a step:' })].concat(types.map(function (t) {
        var b = el('button', { type: 'button', class: 'btn btn-outline-secondary btn-sm', text: t.label, 'data-add': t.type });
        b.addEventListener('click', function () {
          var s = newStep(t.type);
          list.push(s);
          openSet.add(s);
          save();
          render();
        });
        return b;
      })));
    }

    /* The cards of `list`, with the runs of similar requests folded into one line. */
    function drawList(target, list, inLoop, prefix) {
      var runs = runsOf(list, foldStore);
      var i = 0;
      while (i < list.length) {
        var run = runs.filter(function (r) { return r.start === i; })[0];
        var anyOpen = run && list.slice(run.start, run.end + 1).some(function (s) { return openSet.has(s); });
        if (run && !anyOpen && !foldOpen.has(list[run.start])) {
          target.appendChild(foldLine(list, run, prefix));
          i = run.end + 1;
          continue;
        }
        if (run) target.appendChild(unfoldLine(list, run));
        target.appendChild(card(list, list[i], inLoop, prefix + (i + 1)));
        i++;
      }
    }

    /* The folded line of a run, as the server words it (steps_readonly.folds). */
    function foldLine(list, run, prefix) {
      var part = list.slice(run.start, run.end + 1);
      var first = part[0];
      var d = run.line;
      var line = el('div', { class: 'se-row se-row--fold', role: 'button', tabindex: '0', 'aria-expanded': 'false', title: 'Show the ' + part.length + ' steps' }, [
        el('span', { class: 'se-grip se-grip--off', 'aria-hidden': 'true', text: '⋮⋮' }),
        el('span', { class: 'se-idx', text: prefix + (run.start + 1) + '–' + (run.end + 1) }),
        el('span', { class: 'se-verb se-verb--' + d.verb_class, text: d.verb }),
        el('span', { class: 'se-main' }, [el('span', { class: 'se-ttl', text: d.title }), el('span', { class: 'se-sub', text: d.detail })]),
        el('span', { class: 'se-kept' }, [foldOrigin(d), el('span', { class: 'se-chip se-chip--opt', text: d.chip })]),
        el('span', { class: 'se-chev', 'aria-hidden': 'true', text: '▸' })]);
      function unfold() { foldOpen.add(first); render(); }
      line.addEventListener('click', unfold);
      line.addEventListener('keydown', function (e) { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); unfold(); } });
      var paths = part.map(function (s, k) { return stepPath(prefix + (run.start + k + 1)); }).join(' ');
      return el('div', { class: 'se-card se-card--fold', 'data-step-paths': paths }, [line]);
    }

    /* Why the steps of a run show as one line: the group the steps name, or the same request. */
    function foldOrigin(d) {
      if (d.origin === 'pack') return el('span', { class: 'se-chip se-chip--opt', title: 'Steps in a row with the same group', text: 'group' });
      return el('span', { class: 'se-chip se-chip--opt', title: 'Requests in a row to the same method and path', text: 'same request' });
    }

    function unfoldLine(list, run) {
      var n = run.end - run.start + 1;
      var words = run.line.origin === 'pack' ? 'Fold the ' + n + ' steps of ' + run.line.title : 'Fold these ' + n + ' similar steps';
      var b = el('button', { type: 'button', class: 'btn btn-ghost btn-sm', text: words });
      b.addEventListener('click', function () {
        list.slice(run.start, run.end + 1).forEach(function (s) { openSet.delete(s); });
        foldOpen.delete(list[run.start]);
        render();
      });
      return el('div', { class: 'se-unfold' }, [b]);
    }

    function toolbar() {
      var all = el('button', { type: 'button', class: 'btn btn-outline-secondary btn-sm', text: 'Collapse all', 'data-action': 'collapse-all' });
      var open = el('button', { type: 'button', class: 'btn btn-outline-secondary btn-sm', text: 'Expand all', 'data-action': 'expand-all' });
      all.addEventListener('click', function () { openSet = new WeakSet(); foldOpen = new WeakSet(); render(); });
      open.addEventListener('click', function () {
        (function walk(list) { list.forEach(function (s) { openSet.add(s); foldOpen.add(s); walk(s.steps || []); }); })(steps);
        render();
      });
      // The count is the server's (steps_readonly.count_text), updated by each live check.
      countEl = el('span', { text: state.count_text });
      return el('div', { class: 'se-toolbar' }, [el('span', { class: 'se-note' }, [countEl, ' · click a line to open it, drag ⋮⋮ to change the order']), el('span', { class: 'se-spacer' }), all, open]);
    }

    function render() {
      box.textContent = '';
      shown = [];
      if (broken) box.appendChild(el('p', { class: 'form-text', text: 'The stored steps are not a valid list: saving replaces them.' }));
      box.appendChild(toolbar());
      var list = el('div', { class: 'se-list' });
      drawList(list, steps, false, '');
      box.appendChild(list);
      box.appendChild(adder(steps, catalog.types));
      showProblems();
    }

    /* "+ Create the step" of a file no step sends (pack/partials/steps_files.html, from the server). */
    document.addEventListener('click', function (e) {
      var b = e.target.closest && e.target.closest('[data-steps-import]');
      if (!b) return;
      var s = importStep(b.getAttribute('data-steps-import'), '/', b.getAttribute('data-content-type'));
      steps.push(s);
      openSet.add(s);
      save();
      render();
    });
    /* Any change of the form (a step, a member, a secret, a setting) is checked again. */
    if (checkUrl) {
      input.form.addEventListener('input', function () { scheduleCheck(); });
      input.form.addEventListener('change', function () { scheduleCheck(); });
    }
    render();
    if (broken) save();
    scheduleCheck(0);
  }

  function init() {
    document.querySelectorAll('[data-steps-input]').forEach(function (input) {
      if (input.dataset.seReady) return;
      input.dataset.seReady = '1';
      new Editor(input);
    });
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init); else init();
})(typeof window !== 'undefined' ? window : globalThis);
