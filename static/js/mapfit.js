/* Fit to view with a zoom cap, for the lab map and the studio:
   nodes at their normal size, readable link labels.

   NetMap fits a few nodes close together at its maximum zoom (4x): huge icons and labels on
   top of each other. Its public fitToView takes a padding, not a zoom cap, so the cap is a
   padding: the smallest one whose fit stays at MAX_FIT_ZOOM, computed from the box of the
   drawing (the SVG `.netmap-content` group NetMap fits, read with getBBox) as NetMap computes
   its fit, so one fit is done and an animated fit really animates from the view of the user.
   Without that box (not drawn yet), the padding is found by bisection on fits without
   animation, the zoom read with graphToScreen.
   `NetStudioFit.install(map, container)` wraps the map's fitToView (its own "Fit to view"
   control included) and replaces the NetMap autoFit option (create the map with
   `autoFit: false`): it fits on each size change of the container once something is drawn
   (the page fits after its first load itself). It also keeps the mouse wheel over the map for
   the zoom: the page does not scroll when the zoom is at its limit; a side panel with a scroll
   bar keeps its own wheel (scrollsItself). Plain script, no NetMap
   internals. */
(function () {
  'use strict';

  /* Largest zoom of a fit: a small lab (three nodes) fills a good part of the box, readable on a
     projector, and a lone node is not blown up to NetMap's 4x. */
  var MAX_FIT_ZOOM = 1.75;
  /* Default padding of NetMap's fitToView, px on each side. */
  var PADDING = 50;

  /* Zoom of the map now: screen pixels per graph unit. */
  function zoomOf(map) {
    var a = map.graphToScreen({ x: 0, y: 0 });
    var b = map.graphToScreen({ x: 100, y: 0 });
    return a && b ? (b.x - a.x) / 100 : null;
  }

  /* Smallest padding (at least PADDING) whose fit of a drawing box `box` (graph units) in a
     `width` x `height` canvas stays at MAX_FIT_ZOOM. NetMap fits at
     min((width - 2p) / box.width, (height - 2p) / box.height), so the cap holds once one of the
     two terms reaches it. null without a box to fit. */
  function capPadding(box, width, height) {
    if (!box || !(box.width > 0) || !(box.height > 0) || !(width > 0) || !(height > 0)) return null;
    var p = Math.min((width - MAX_FIT_ZOOM * box.width) / 2, (height - MAX_FIT_ZOOM * box.height) / 2);
    return Math.max(PADDING, Math.ceil(p));
  }

  /* The box NetMap fits and the size of its canvas, null before the first drawing. */
  function drawing(container) {
    var svg = container.querySelector('svg');
    var content = svg && svg.querySelector('.netmap-content');
    if (!content || typeof content.getBBox !== 'function') return null;
    var box;
    try {
      box = content.getBBox();
    } catch (e) {
      return null; // not rendered (Firefox throws on a hidden element)
    }
    return { box: box, width: svg.clientWidth || container.clientWidth, height: svg.clientHeight || container.clientHeight };
  }

  function install(map, container) {
    var fit = map.fitToView.bind(map);
    map.fitToView = function (options) {
      var opts = Object.assign({}, options || {});
      if (opts.padding !== undefined) return fit(opts);
      var drawn = drawing(container);
      var direct = drawn && capPadding(drawn.box, drawn.width, drawn.height);
      if (direct) return fit(Object.assign(opts, { padding: direct }));
      /* The zoom of a fit falls as its padding grows: bisection, each try a fit without
         animation (no paint). */
      var at = function (padding) {
        fit({ animate: false, padding: padding });
        return zoomOf(map);
      };
      var rect = container.getBoundingClientRect();
      var padding = PADDING;
      if (at(PADDING) > MAX_FIT_ZOOM) {
        var low = PADDING;
        var high = Math.max(PADDING, Math.floor(Math.min(rect.width, rect.height) / 2) - 1);
        while (high - low > 1) {
          var mid = Math.floor((low + high) / 2);
          if (at(mid) > MAX_FIT_ZOOM) low = mid;
          else high = mid;
        }
        padding = high;
        if (opts.animate === false) at(padding);
      }
      if (opts.animate === false) return map;
      return fit(Object.assign(opts, { padding: padding }));
    };
    var last = null;
    if (typeof ResizeObserver === 'function') {
      new ResizeObserver(function () {
        var rect = container.getBoundingClientRect();
        if (!(rect.width > 0) || !(rect.height > 0)) { last = null; return; }
        if (last && last.width === rect.width && last.height === rect.height) return;
        if (!Object.keys(map.getPositions() || {}).length) return; // nothing drawn yet
        map.fitToView({ animate: false });
        last = { width: rect.width, height: rect.height };
      }).observe(container);
    }
    container.addEventListener('wheel', function (e) {
      if (!scrollsItself(e.target, container)) e.preventDefault();
    }, { passive: false });
  }

  /* Whether the wheel over `target` scrolls a box of its own inside the map container: a side
     panel with a scroll bar (#map-side). The map then leaves the wheel to the browser, the box
     scrolls (its overscroll-behavior keeps the page still at the ends). */
  function scrollsItself(target, container) {
    for (var node = target; node && node !== container; node = node.parentElement) {
      if (node.nodeType !== 1) continue;
      var overflow = getComputedStyle(node).overflowY;
      if ((overflow === 'auto' || overflow === 'scroll') && node.scrollHeight > node.clientHeight) return true;
    }
    return false;
  }

  /* What the page puts under an element, whatever the element's own height: its bottom margin
     or the siblings under it, then the bottom padding and border of each ancestor up to the
     body. The lab map box takes the rest of the window (labmap.js fitHeight). Not the page
     height minus the element bottom: the shell fills the window (min-height: 100vh), so the
     empty space under a box too small would count, and the box would never grow again. */
  function spaceBelow(el) {
    var total = 0;
    for (var node = el; node.parentElement && node !== document.body; node = node.parentElement) {
      var bottom = node.getBoundingClientRect().bottom;
      var tail = parseFloat(getComputedStyle(node).marginBottom) || 0;
      for (var sib = node.nextElementSibling; sib; sib = sib.nextElementSibling) {
        var s = getComputedStyle(sib);
        if (s.display === 'none' || s.position === 'absolute' || s.position === 'fixed') continue;
        var r = sib.getBoundingClientRect();
        if (r.top < bottom - 1) continue; // beside the element, not under it
        tail = Math.max(tail, r.bottom + (parseFloat(s.marginBottom) || 0) - bottom);
      }
      var parent = getComputedStyle(node.parentElement);
      total += tail + (parseFloat(parent.paddingBottom) || 0) + (parseFloat(parent.borderBottomWidth) || 0);
    }
    return Math.max(0, total);
  }

  window.NetStudioFit = { install: install, spaceBelow: spaceBelow, scrollsItself: scrollsItself, capPadding: capPadding, MAX_FIT_ZOOM: MAX_FIT_ZOOM };
})();
