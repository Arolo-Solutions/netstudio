/* Helpers shared by the scripts of NetStudio: a size in bytes, a DOM element, a copy to
   the clipboard. A classic script that sets globalThis.NS, loaded in <head> by base.html before
   every other script; the studio modules import it for that effect (in the browser and in the
   node tests). It also copies any [data-copy] element's value when it is clicked. */
(function (root) {
  'use strict';
  if (root.NS) return;

  /* `2.4 GB`, `512.0 MB`, `900 bytes`: binary units, one decimal from KB on. */
  function formatBytes(n) {
    var units = ['bytes', 'KB', 'MB', 'GB', 'TB'];
    var i = 0;
    while (n >= 1024 && i < units.length - 1) { n /= 1024; i += 1; }
    return (i ? n.toFixed(1) : n) + ' ' + units[i];
  }

  var PROPERTIES = ['value', 'checked', 'disabled', 'selected', 'open'];

  /* A DOM element: `attrs` are attributes (`class`, `text` and the properties of PROPERTIES
     apart); the children, after `attrs`, are nodes, strings (as text) or arrays of them, at any
     depth; null, undefined, false and '' are skipped. */
  function el(tag, attrs) {
    var node = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (key) {
      var value = attrs[key];
      if (value === null || value === undefined || value === false) return;
      if (key === 'class') node.className = value;
      else if (key === 'text') node.textContent = value;
      else if (key === 'value') node.value = value;
      else if (PROPERTIES.indexOf(key) >= 0) node[key] = true;
      else node.setAttribute(key, value === true ? '' : value);
    });
    var children = Array.prototype.slice.call(arguments, 2).flat(Infinity);
    children.forEach(function (child) {
      if (child === null || child === undefined || child === false || child === '') return;
      node.append(typeof child === 'object' ? child : document.createTextNode(String(child)));
    });
    return node;
  }

  /* Copies `text`, then says so: a "Copied" toast (the notify event of main.js) and, on the
     element clicked, .is-copied for a moment. */
  function copy(text, source) {
    if (!root.navigator || !root.navigator.clipboard) return Promise.resolve(false);
    return root.navigator.clipboard.writeText(text).then(function () {
      document.dispatchEvent(new CustomEvent('notify', { detail: { status: 'success', message: 'Copied' } }));
      if (source) {
        source.classList.add('is-copied');
        setTimeout(function () { source.classList.remove('is-copied'); }, 900);
      }
      return true;
    }, function () { return false; });
  }

  root.NS = { formatBytes: formatBytes, el: el, copy: copy };

  if (typeof document !== 'undefined' && document.addEventListener) {
    document.addEventListener('click', function (e) {
      var source = e.target.closest && e.target.closest('[data-copy]');
      if (source) copy(source.getAttribute('data-copy'), source);
    });
  }
})(globalThis);
