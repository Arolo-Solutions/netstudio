/* Rows a form adds and removes in place, with no round trip (the template form and the stack
   form). The markup of a new row is an inert <template> of the page, written by the server; a
   button says which one and where it goes:

     data-row-add="<template id>"  the row to add;
     data-row-into="<selector>"    the element it is appended to (else: before the button);
     data-row-index="<n>"          the index written for __i__ / __prefix__ in the row, or
     data-row-next="<n>"           the next index, counted up by each row added, or
     data-row-total="<selector>"   the TOTAL_FORMS input of a Django formset, counted up.

   A [data-row-remove] button removes its closest [data-row]. A new row gets `htmx:load`, so an
   advanced select in it is set up. Nothing here checks a value: the server does, on save. */
(function () {
  'use strict';

  function nextIndex(button) {
    var total = button.dataset.rowTotal && document.querySelector(button.dataset.rowTotal);
    if (total) {
      var current = total.value;
      total.value = String(parseInt(current, 10) + 1);
      return current;
    }
    if (button.dataset.rowNext !== undefined) {
      var next = button.dataset.rowNext;
      button.dataset.rowNext = String(parseInt(next, 10) + 1);
      return next;
    }
    return button.dataset.rowIndex || '0';
  }

  document.addEventListener('click', function (event) {
    var add = event.target.closest('[data-row-add]');
    if (add) {
      var index = nextIndex(add);
      var holder = document.createElement('div');
      holder.innerHTML = document.getElementById(add.dataset.rowAdd).innerHTML
        .split('__prefix__').join(index).split('__i__').join(index);
      var row = holder.firstElementChild;
      var into = add.dataset.rowInto && document.querySelector(add.dataset.rowInto);
      if (into) into.appendChild(row);
      else add.parentNode.insertBefore(row, add);
      row.dispatchEvent(new CustomEvent('htmx:load', { bubbles: true, detail: { elt: row } }));
      var first = row.querySelector('input.form-control, textarea');
      if (first) first.focus();
      return;
    }
    var remove = event.target.closest('[data-row-remove]');
    if (remove) {
      event.preventDefault();
      var gone = remove.closest('[data-row]');
      var parent = gone.parentNode;
      gone.remove();
      // What reads the rows (the values panel of the steps editor) hears that one went.
      parent.dispatchEvent(new Event('change', { bubbles: true }));
    }
  });
})();
