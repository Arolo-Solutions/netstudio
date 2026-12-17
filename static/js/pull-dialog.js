/* Pull dialog (images/pull): the repository field is a combobox, and a folder is pulled at once.

   Combobox. The server answers the repository list for what is typed (Docker Hub search, Harbor,
   JFrog or the v2 catalog) into #pull-repos. Without this script that list stays below the field;
   with it, the list is a popover under the field: it opens on focus, click, typing and the
   caret, and closes when an image is picked, on Escape, on a click outside and when the focus
   leaves. Keyboard (WAI-ARIA combobox): Down / Up move in the list (Down opens it), Enter picks
   the active row (without one, Enter submits the typed reference as before), Escape closes.

   Folder. Typing `netos/` offers "All images of netos/"; the tag panel then lists the images
   with a box each. The All box and the count of the Pull button follow the boxes.

   Another registry: the server draws the repository field and the tag panel again, empty
   (images:pull_registry); nothing is reset here. */
(function () {
  'use strict';

  function box() { return document.getElementById('pull-combo'); }
  // field(): the search box of the panel (focus, keys). value(): the hidden field that is submitted.
  function field() { return document.getElementById('pull-search'); }
  function value() { return document.getElementById('pull-repository'); }
  function rows() { return Array.prototype.slice.call(document.querySelectorAll('#pull-repos .row-item')); }

  var picked = false;

  function activeIndex() {
    var list = rows();
    for (var i = 0; i < list.length; i++) if (list[i].classList.contains('is-kbd')) return i;
    return -1;
  }

  function clearKeyboard() {
    rows().forEach(function (row) { row.classList.remove('is-kbd'); });
  }

  // What is typed in the search box becomes the repository when it is validated (Enter, or the
  // panel closing without a pick): until then the trigger keeps the value picked before.
  function commit() {
    var input = field();
    var hidden = value();
    if (!input || !hidden) return;
    var text = input.value.trim();
    if (!text || text === hidden.value) return;
    hidden.value = text;
    hidden.dispatchEvent(new Event('input', { bubbles: true }));
    hidden.dispatchEvent(new Event('change', { bubbles: true }));
  }

  function setOpen(open) {
    var combo = box();
    if (!combo || !combo.classList.contains('js-combo')) return;
    combo.classList.toggle('is-open', open);
    var input = field();
    if (input) input.setAttribute('aria-expanded', open ? 'true' : 'false');
    if (!open) {
      if (!picked) commit();
      clearKeyboard();
      updateLabel();
      // The search box starts empty at the next opening: the picked value is on the trigger.
      if (input && input.value) {
        input.value = '';
        if (window.htmx) window.htmx.trigger(input, 'refresh');
      }
    }
  }

  function isOpen() {
    var combo = box();
    return !!combo && combo.classList.contains('is-open');
  }

  function move(delta) {
    var list = rows();
    if (!list.length) return;
    var index = activeIndex();
    var next = index < 0 ? (delta > 0 ? 0 : list.length - 1) : Math.min(list.length - 1, Math.max(0, index + delta));
    clearKeyboard();
    list[next].classList.add('is-kbd');
    list[next].scrollIntoView({ block: 'nearest' });
  }

  // The trigger of the combobox shows the repository typed or picked.
  function updateLabel() {
    var input = value();
    var label = document.querySelector('#pull-combo [data-combo-label]');
    if (input && label) label.textContent = input.value;
  }

  function enhance() {
    var combo = box();
    if (combo && !combo.classList.contains('js-combo')) {
      combo.classList.add('js-combo');
    }
    updateLabel();
  }

  function updateFolder() {
    var panel = document.getElementById('pull-folder');
    if (!panel) return;
    var boxes = Array.prototype.slice.call(panel.querySelectorAll('input[name="repos"]'));
    var checked = boxes.filter(function (item) { return item.checked; }).length;
    var all = panel.querySelector('[data-folder-all]');
    if (all) {
      all.checked = checked === boxes.length;
      all.indeterminate = checked > 0 && checked < boxes.length;
    }
    var count = panel.querySelector('[data-folder-count]');
    if (count) count.textContent = String(checked);
    var submit = document.getElementById('pull-folder-submit');
    if (submit) submit.disabled = checked === 0;
  }

  document.addEventListener('DOMContentLoaded', enhance);
  document.addEventListener('htmx:load', enhance);
  document.addEventListener('htmx:afterSwap', function (event) {
    if (event.target && event.target.id === 'pull-repos') clearKeyboard();
    updateFolder();
    updateLabel();
  });

  document.addEventListener('focusin', function (event) {
    if (event.target === field()) {
      if (picked) { picked = false; return; }
      setOpen(true);
    }
  });

  document.addEventListener('click', function (event) {
    var target = event.target;
    var combo = box();
    if (!combo) return;
    var toggle = target.closest && target.closest('[data-combo-toggle]');
    if (toggle) {
      event.preventDefault();
      var input = field();
      if (isOpen()) { setOpen(false); } else { setOpen(true); if (input) input.focus(); }
      return;
    }
    var row = target.closest && target.closest('#pull-repos .row-item');
    if (row) {
      // The row sets the field and fires the change itself (hyperscript, which halts the event:
      // this listener is on the capture phase to see the click first); the list then closes.
      picked = true;
      setOpen(false);
      picked = false;
      return;
    }
    if (target === field()) { setOpen(true); return; }
    if (!combo.contains(target)) setOpen(false);
  }, true);

  document.addEventListener('input', function (event) {
    if (event.target === field()) setOpen(true);
  });

  document.addEventListener('change', function (event) {
    if (event.target === value()) updateLabel();
  });

  document.addEventListener('change', function (event) {
    var target = event.target;
    if (!target || !target.matches) return;
    if (target.matches('[data-folder-all]')) {
      var panel = document.getElementById('pull-folder');
      if (panel) {
        Array.prototype.forEach.call(panel.querySelectorAll('input[name="repos"]'), function (item) {
          item.checked = target.checked;
        });
      }
    }
    if (target.matches('[data-folder-all], #pull-folder input[name="repos"]')) updateFolder();
  });

  document.addEventListener('keydown', function (event) {
    if (event.target !== field()) return;
    var key = event.key;
    if (key === 'ArrowDown' || key === 'ArrowUp') {
      event.preventDefault();
      if (!isOpen()) { setOpen(true); }
      move(key === 'ArrowDown' ? 1 : -1);
    } else if (key === 'Enter') {
      var index = activeIndex();
      if (isOpen() && index >= 0) {
        event.preventDefault();
        rows()[index].click();
      } else {
        commit();
      }
    } else if (key === 'Escape') {
      if (isOpen()) {
        event.preventDefault();
        event.stopPropagation();
        event.target.value = '';
        setOpen(false);
      }
    }
  }, true);

  document.addEventListener('focusout', function (event) {
    var combo = box();
    if (!combo || !combo.contains(event.target)) return;
    var next = event.relatedTarget;
    if (next && combo.contains(next)) return;
    window.setTimeout(function () {
      var current = document.activeElement;
      if (!combo.contains(current)) setOpen(false);
    }, 0);
  });
})();
