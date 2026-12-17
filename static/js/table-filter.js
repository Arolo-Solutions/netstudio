/* The filter of a table column (design book, prelude tables: filter-component;
   apps/core/templates/tables/filter.html). Loaded by base.html on every page. A click on the
   filter icon of a header opens its menu; a choice puts its value in the hidden field of the
   filter and sends the form of the table (its htmx swaps the table). Escape or a click outside
   closes the menu; the arrow keys move between the choices. */
(function () {
  'use strict';

  function menuOf(toggle) {
    return toggle.parentElement.querySelector('.dropdown-menu');
  }

  function close(toggle) {
    const menu = menuOf(toggle);
    if (menu) menu.classList.remove('show');
    toggle.setAttribute('aria-expanded', 'false');
  }

  function closeAll(except) {
    document.querySelectorAll('[data-table-filter][aria-expanded="true"]').forEach(function (t) {
      if (t !== except) close(t);
    });
  }

  document.addEventListener('click', function (e) {
    const toggle = e.target.closest('[data-table-filter]');
    if (toggle) {
      const menu = menuOf(toggle);
      const open = menu && !menu.classList.contains('show');
      closeAll(toggle);
      if (!menu) return;
      menu.classList.toggle('show', open);
      toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
      if (open) {
        const current = menu.querySelector('[aria-checked="true"]') || menu.querySelector('.dropdown-item');
        if (current) current.focus();
      }
      return;
    }
    const item = e.target.closest('.table-filter .dropdown-item');
    if (item) {
      const filter = item.closest('.table-filter');
      const hidden = filter.querySelector('input[type=hidden]');
      const toggle = filter.querySelector('[data-table-filter]');
      hidden.value = item.dataset.value;
      close(toggle);
      // The focus goes back to the icon: htmx gives it back after the swap (same id).
      toggle.focus();
      if (hidden.form) hidden.form.requestSubmit();
      return;
    }
    if (!e.target.closest('.table-filter')) closeAll(null);
  });

  document.addEventListener('keydown', function (e) {
    const menu = e.target.closest && e.target.closest('.table-filter .dropdown-menu.show');
    if (!menu) return;
    const items = Array.prototype.slice.call(menu.querySelectorAll('.dropdown-item'));
    const index = items.indexOf(e.target);
    if (e.key === 'Escape') {
      const toggle = menu.parentElement.querySelector('[data-table-filter]');
      close(toggle);
      toggle.focus();
    } else if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault();
      const next = items[(index + (e.key === 'ArrowDown' ? 1 : items.length - 1)) % items.length];
      if (next) next.focus();
    }
  });
})();
