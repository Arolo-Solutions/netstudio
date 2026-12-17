/* Advanced select: behaviour only. The server renders the whole widget
   (apps/core/advanced_select.py, core/widgets/advanced_select.html): the native <select>, which
   carries the value, its `change` and its htmx attributes; the trigger; the panel with its search
   box and one row per option; the chips of a multiple select. This script builds no HTML: it
   opens and closes the panel, hides the rows that do not match, and on a pick sets the select,
   shows or hides a chip, sets the text of the trigger and fires `change` on the select.

   - Single: a pick closes the panel. Multiple: a pick adds or removes the option and keeps the
     panel open; Backspace in the empty search removes the last one; a chip's x removes it.
   - Multiple: the field itself is the search box (no search box in the panel): a click, a
     letter typed or Down opens the panel; its placeholder shows the search hint while open.
   - Search: every word typed must be in the row's `data-search` (label and meta, lower case).
   - Keyboard: Down / Up move (Down opens from the trigger), Home / End jump, Enter picks,
     Escape closes the panel only (not the modal around it), Tab closes.
   - A value set by another script (`change` on the select) shows on the trigger and the rows.
   - A list whose options depend on another field is a server partial swapped by htmx: it is set
     up on `htmx:load`, never rebuilt here.

   filterOptions and moveActive have no DOM: they run under `node --test` (tests/js/). */

/* The options matching `query`: each word of it (case ignored) in the label or the meta. */
export function filterOptions(options, query) {
  const words = String(query || '').toLowerCase().split(/\s+/).filter(Boolean);
  if (!words.length) return options.slice();
  return options.filter((option) => {
    const text = `${option.label} ${option.meta || ''}`.toLowerCase();
    return words.every((word) => text.includes(word));
  });
}

/* The next active index from `index` among `count` items: delta +1 / -1, or 'first' / 'last'.
   -1 (none active) goes to the first with Down and to the last with Up. */
export function moveActive(index, count, delta) {
  if (!count) return -1;
  if (delta === 'first') return 0;
  if (delta === 'last') return count - 1;
  if (index < 0) return delta > 0 ? 0 : count - 1;
  return Math.min(count - 1, Math.max(0, index + delta));
}

/* The open lists: wrap -> its close function (one at a time). */
const OPEN = new Map();

function setUp(wrap) {
  if (wrap.dataset.asReady) return;
  wrap.dataset.asReady = '1';
  const select = wrap.querySelector('select');
  const trigger = wrap.querySelector('.as-trigger');
  const text = trigger.querySelector('.as-text');
  // A multiple select is typed into in place: the trigger is the search box.
  const inline = trigger.tagName === 'INPUT';
  const search = inline ? trigger : wrap.querySelector('.as-search input');
  const hint = inline ? { closed: trigger.placeholder, open: trigger.dataset.searchPlaceholder || trigger.placeholder } : null;
  const list = wrap.querySelector('.as-options');
  const headings = Array.from(wrap.querySelectorAll('.as-group'));
  const none = wrap.querySelector('.as-none');
  const chips = Array.from(wrap.querySelectorAll('.as-chip'));
  const multiple = select.multiple;
  const optionOf = (value) => Array.from(select.options).find((o) => o.value === value);
  const entries = Array.from(wrap.querySelectorAll('.as-item')).map((item) => ({
    item,
    li: item.parentNode,
    option: optionOf(item.dataset.value),
    label: item.dataset.search || '',
  }));

  // The native select stays for the form and the scripts; the trigger takes the focus.
  select.tabIndex = -1;
  select.setAttribute('aria-hidden', 'true');
  select.addEventListener('focus', () => trigger.focus());
  const label = select.id ? document.querySelector(`label[for="${select.id}"]`) : null;
  if (label) {
    if (!trigger.hasAttribute('aria-label')) trigger.setAttribute('aria-label', label.textContent.trim());
    label.addEventListener('click', (event) => { event.preventDefault(); trigger.focus(); });
  }

  let shown = entries;
  let active = -1;

  function sync() {
    entries.forEach((entry) => {
      const on = !!(entry.option && entry.option.selected);
      entry.item.classList.toggle('active', on);
      entry.item.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    chips.forEach((chip) => {
      const option = optionOf(chip.dataset.value);
      chip.hidden = !(option && option.selected);
    });
    if (!multiple && text) {
      const option = select.options[select.selectedIndex];
      const chosen = option ? option.textContent.trim() : '';
      text.textContent = chosen || wrap.dataset.placeholder || '';
      trigger.classList.toggle('as-placeholder', !chosen);
    }
    trigger.disabled = select.disabled;
  }

  function draw() {
    const visible = new Set(shown);
    entries.forEach((entry) => { entry.li.hidden = !visible.has(entry); });
    headings.forEach((heading) => {
      heading.hidden = !entries.some((e) => visible.has(e) && e.li.dataset.group === heading.dataset.group);
    });
    if (none) none.hidden = shown.length > 0;
    entries.forEach((entry) => entry.item.classList.remove('is-kbd'));
    const current = shown[active];
    if (current) {
      current.item.classList.add('is-kbd');
      current.item.scrollIntoView({ block: 'nearest' });
      search.setAttribute('aria-activedescendant', current.item.id);
    } else {
      search.removeAttribute('aria-activedescendant');
    }
  }

  function filter() {
    shown = filterOptions(entries, search.value);
    active = search.value && shown.length ? 0 : -1;
    draw();
  }

  const isOpen = () => wrap.classList.contains('is-open');

  function close() {
    if (!isOpen()) return;
    wrap.classList.remove('is-open');
    trigger.setAttribute('aria-expanded', 'false');
    search.setAttribute('aria-expanded', 'false');
    if (hint) search.placeholder = hint.closed;
    search.value = '';
    shown = entries;
    active = -1;
    draw();
    OPEN.delete(wrap);
  }

  function open() {
    OPEN.forEach((closeOther) => closeOther());
    wrap.classList.add('is-open');
    trigger.setAttribute('aria-expanded', 'true');
    search.setAttribute('aria-expanded', 'true');
    if (hint) search.placeholder = hint.open;
    OPEN.set(wrap, close);
    search.focus();
    const chosen = entries.find((entry) => entry.option && entry.option.selected);
    if (chosen && !multiple) chosen.item.scrollIntoView({ block: 'nearest' });
  }

  function changed() {
    select.dispatchEvent(new Event('change', { bubbles: true }));
  }

  function toggle(entry) {
    if (!entry.option || entry.option.disabled || select.disabled) return;
    entry.option.selected = !entry.option.selected;
    sync();
    changed();
  }

  function pick(entry) {
    if (!entry.option || entry.option.disabled) return;
    if (multiple) {
      toggle(entry);
      search.focus();
      return;
    }
    select.value = entry.option.value;
    sync();
    close();
    trigger.focus();
    changed();
  }

  if (inline) {
    // A click in the field opens the panel; it never closes it while typing.
    trigger.addEventListener('click', () => { if (!isOpen()) open(); });
  } else {
    trigger.addEventListener('click', () => { if (isOpen()) close(); else open(); });
    trigger.addEventListener('keydown', (event) => {
      if ((event.key === 'ArrowDown' || event.key === 'ArrowUp') && !isOpen()) {
        event.preventDefault();
        open();
      }
    });
  }
  list.addEventListener('mousedown', (event) => event.preventDefault());
  list.addEventListener('click', (event) => {
    const item = event.target.closest('.as-item');
    const entry = item && entries.find((e) => e.item === item);
    if (entry) pick(entry);
  });
  chips.forEach((chip) => {
    chip.querySelector('.as-chip-remove').addEventListener('click', () => {
      const entry = entries.find((e) => e.item.dataset.value === chip.dataset.value);
      if (entry) toggle(entry);
      trigger.focus();
    });
  });
  search.addEventListener('input', () => {
    if (!isOpen()) open();
    filter();
  });
  search.addEventListener('keydown', (event) => {
    const key = event.key;
    if (inline && !isOpen() && (key === 'ArrowDown' || key === 'ArrowUp')) {
      event.preventDefault();
      open();
    } else if (key === 'ArrowDown' || key === 'ArrowUp') {
      event.preventDefault();
      active = moveActive(active, shown.length, key === 'ArrowDown' ? 1 : -1);
      draw();
    } else if (key === 'Home' || key === 'End') {
      event.preventDefault();
      active = moveActive(active, shown.length, key === 'Home' ? 'first' : 'last');
      draw();
    } else if (key === 'Enter') {
      event.preventDefault();
      if (!isOpen()) return;
      const current = shown[active] || shown[0];
      if (current) pick(current);
    } else if (key === 'Escape') {
      if (!isOpen()) return;
      event.preventDefault();
      event.stopPropagation();
      close();
      trigger.focus();
    } else if (key === 'Backspace' && multiple && !search.value) {
      const chosen = entries.filter((entry) => entry.option && entry.option.selected);
      if (chosen.length) toggle(chosen[chosen.length - 1]);
    } else if (key === 'Tab') {
      close();
    }
  });
  select.addEventListener('change', sync);
  sync();
}

export function enhance(root) {
  const scope = root || document;
  const wraps = Array.from(scope.querySelectorAll ? scope.querySelectorAll('[data-as]') : []);
  if (scope.matches && scope.matches('[data-as]')) wraps.unshift(scope);
  wraps.forEach(setUp);
}

if (typeof document !== 'undefined') {
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => enhance(document));
  } else {
    enhance(document);
  }
  document.addEventListener('htmx:load', (event) => enhance(event.target));
  // A click outside an open list closes it; a list taken out of the page is forgotten.
  document.addEventListener('click', (event) => {
    OPEN.forEach((close, wrap) => {
      if (!wrap.isConnected) OPEN.delete(wrap);
      else if (!wrap.contains(event.target)) close();
    });
  });
}
