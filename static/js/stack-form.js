/* Stack form: what changes on screen as a member is typed, with no round trip.
   The name in the head of a member card follows its Name field; the "web" badge follows the
   Web member radio. Rows and members are added and removed by form-rows.js. Nothing here checks
   a value: the server does, on save.

   Members tab: the list on the left (#stack-member-list, one button per member, written by the
   server) picks the card shown; a card shows one of its parts at a time (General, Environment,
   Volumes, Ports, Files, Advanced). The item of a new member is the server's too
   (#member-pick-template). Without this script every card and every part shows.

   Unsaved changes: the first change of a posted field of #stack-form (the steps editor writes
   its hidden input, a row added or removed counts too) shows the bar #stack-dirty, written by
   the server, with Save stack and Discard (a reload). It does not say which field changed, and
   leaving the page asks nothing (no browser dialog). */
(function () {
  'use strict';
  var form = document.getElementById('stack-form');
  var dirty = document.getElementById('stack-dirty');
  if (form && dirty) {
    var mark = function () { dirty.hidden = false; };
    // Only what is posted: a search box of the steps editor has no name and changes nothing.
    var onField = function (event) { if (event.target && event.target.name) mark(); };
    form.addEventListener('input', onField);
    form.addEventListener('change', onField);
    form.addEventListener('click', function (event) {
      if (event.target.closest('[data-row-add], [data-row-remove]')) mark();
    });
    form.addEventListener('submit', function () { dirty.hidden = true; });
  }

  var box = document.getElementById('stack-members');
  if (!box) return;
  var list = document.getElementById('stack-member-list');
  var picks = list && list.querySelector('[data-picks]');

  function members() { return Array.prototype.slice.call(box.querySelectorAll('[data-member]')); }
  function pickOf(member) { return picks && picks.querySelector('[data-member-pick="' + member.dataset.memberIndex + '"]'); }

  function showPart(member, name) {
    member.querySelectorAll('[data-sub-target]').forEach(function (b) {
      var on = b.dataset.subTarget === name;
      b.classList.toggle('active', on);
      b.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    member.querySelectorAll('[data-sub]').forEach(function (p) { p.hidden = p.dataset.sub !== name; });
  }

  function recount(member) {
    member.querySelectorAll('[data-sub-count]').forEach(function (cnt) {
      var part = member.querySelector('[data-sub="' + cnt.dataset.subCount + '"]');
      cnt.textContent = String(part ? part.querySelectorAll('[data-pairs] > [data-row]').length : 0);
    });
  }

  function setUp(member) {
    if (member.dataset.ready) return;
    member.dataset.ready = '1';
    var tabs = member.querySelector('[data-subtabs]');
    if (!tabs) return;
    tabs.hidden = false;
    var more = member.querySelector('.sf-more');
    if (more) more.open = true;
    showPart(member, 'general');
  }

  function show(member) {
    members().forEach(function (m) {
      var on = m === member;
      m.classList.toggle('is-current', on);
      if (on) m.open = true;
      var pick = pickOf(m);
      if (pick) { pick.classList.toggle('is-current', on); pick.setAttribute('aria-current', on ? 'true' : 'false'); }
    });
  }

  function sync(member) {
    var pick = pickOf(member);
    if (!pick) return;
    var key = member.querySelector('[data-key-input]');
    var radio = member.querySelector('[data-web-radio]');
    var image = member.querySelector('[data-image-input]');
    var template = member.querySelector('select[name$="_template"]');
    pick.querySelector('[data-pick-name]').textContent = (key && key.value) || 'new member';
    pick.querySelector('[data-pick-web]').hidden = !(radio && radio.checked);
    pick.querySelector('[data-pick-image]').textContent = (image && image.value) || (template && template.value) || '';
  }

  box.addEventListener('input', function (event) {
    var input = event.target;
    var member = input.closest('[data-member]');
    if (!member) return;
    if (input.matches('[data-key-input]')) {
      member.querySelector('[data-member-name]').textContent = input.value || 'new member';
    }
    sync(member);
  });

  box.addEventListener('change', function (event) {
    if (event.target.matches('[data-web-radio]')) {
      members().forEach(function (member) {
        var radio = member.querySelector('[data-web-radio]');
        member.querySelector('.sf-web-badge').hidden = !(radio && radio.checked);
      });
    }
    members().forEach(function (member) { sync(member); recount(member); });
  });

  box.addEventListener('click', function (event) {
    var tab = event.target.closest('[data-sub-target]');
    if (tab) { showPart(tab.closest('[data-member]'), tab.dataset.subTarget); return; }
    // A row added by form-rows.js (same click): count it once it is in.
    var add = event.target.closest('[data-row-add]');
    if (add) setTimeout(function () { recount(add.closest('[data-member]')); }, 0);
  });

  if (!list || !picks) return;
  document.getElementById('stack-members-two').classList.add('is-two');
  list.hidden = false;
  members().forEach(setUp);

  picks.addEventListener('click', function (event) {
    var pick = event.target.closest('[data-member-pick]');
    if (!pick) return;
    var member = box.querySelector('[data-member-index="' + pick.dataset.memberPick + '"]');
    if (member) show(member);
  });

  // A member added (form-rows.js appends its card) or removed: its item of the list follows.
  new MutationObserver(function (changes) {
    changes.forEach(function (change) {
      Array.prototype.forEach.call(change.addedNodes, function (node) {
        if (!node.matches || !node.matches('[data-member]')) return;
        var holder = document.createElement('div');
        holder.innerHTML = document.getElementById('member-pick-template').innerHTML.split('__i__').join(node.dataset.memberIndex);
        picks.appendChild(holder.firstElementChild);
        setUp(node);
        show(node);
      });
      Array.prototype.forEach.call(change.removedNodes, function (node) {
        if (!node.matches || !node.matches('[data-member]')) return;
        var pick = picks.querySelector('[data-member-pick="' + node.dataset.memberIndex + '"]');
        if (pick) pick.remove();
        if (members().length) show(members()[0]);
      });
    });
  }).observe(box, { childList: true });

  var first = box.querySelector('.sf-member--error') || members()[0];
  if (first) show(first);
})();
