/* SVG and Draw.io exports of the lab map. The SVG is a file
   that looks like the map on screen, in the theme of the page; the Draw.io file (end of this
   file) is a diagram to edit.

   NetMap's exportSVG() serializes its <svg> as it is in the page: the look comes from
   netmap.css (classes and CSS variables), which the file does not carry, so a viewer draws link
   paths filled in black, hidden labels and no background. Here each element of that copy gets
   the computed style of its live twin inlined (fill, stroke, fonts, opacity...: the colours of
   the current theme resolved), elements not displayed are dropped, the zoom and pan of the user
   are replaced by a viewBox around the whole drawing, and a background rectangle of the map
   colour goes under it. Device icons are inline SVG in NetMap (no sprite <use>), so they come
   with the copy; labels keep the font of the screen (NetMap draws them in system-ui).

   Plain script (no NetMap internals): it reads the public exportSVG() and the rendered
   <svg> of the container for the computed styles. `NetStudioMapExport.inline` is the pure part,
   tested in tests/js/mapexport.test.mjs. */
(function () {
  'use strict';

  /* What gives an SVG element its look. `display` is handled apart: not displayed, dropped. */
  var PROPS = [
    'fill', 'fill-opacity', 'fill-rule', 'stroke', 'stroke-width', 'stroke-opacity',
    'stroke-dasharray', 'stroke-linecap', 'stroke-linejoin', 'opacity', 'color', 'visibility',
    'font-family', 'font-size', 'font-weight', 'font-style', 'text-anchor', 'dominant-baseline',
    'paint-order'
  ];
  /* Space around the drawing, in graph units. */
  var PAD = 32;
  /* Size of the file against graph units: the map fits at up to 1.25 on screen (mapfit.js),
     so 1.5 opens about as big as the screen, link labels readable. */
  var SCALE = 1.5;
  var SVG_NS = 'http://www.w3.org/2000/svg';

  /* Copy the computed style of each element of `live` onto its twin in `copy` (same tree,
     walked in parallel by child index) and drop the elements not displayed. `styleOf(el)`
     returns a CSSStyleDeclaration-like object (getComputedStyle). */
  function inline(live, copy, styleOf) {
    var style = styleOf(live);
    if (style.getPropertyValue('display') === 'none') return false;
    var parts = [];
    PROPS.forEach(function (name) {
      var value = style.getPropertyValue(name);
      if (value) parts.push(name + ':' + value);
    });
    if (parts.length) copy.setAttribute('style', parts.join(';'));
    var liveKids = live.children || [];
    var copyKids = Array.prototype.slice.call(copy.children || []);
    var gone = [];
    for (var i = 0; i < liveKids.length && i < copyKids.length; i++) {
      if (!inline(liveKids[i], copyKids[i], styleOf)) gone.push(copyKids[i]);
    }
    gone.forEach(function (node) { node.parentNode.removeChild(node); });
    return true;
  }

  /* The first colour that is not transparent, from `el` up to the page. */
  function backgroundOf(el) {
    for (var node = el; node && node.nodeType === 1; node = node.parentElement) {
      var value = getComputedStyle(node).backgroundColor;
      if (value && value !== 'transparent' && !/^rgba\(.*,\s*0\)$/.test(value)) return value;
    }
    return '#ffffff';
  }

  /* The <svg> NetMap serialized, as a DOM tree we can change; a deep copy of the live one when
     the string does not parse. */
  function copyOf(map, live) {
    var text = map.exportSVG();
    if (text) {
      var doc = new DOMParser().parseFromString(text, 'image/svg+xml');
      var root = doc.documentElement;
      if (root && root.nodeName.toLowerCase() === 'svg' && !doc.getElementsByTagName('parsererror').length) return root;
    }
    return live.cloneNode(true);
  }

  /* The SVG file of `map` drawn in `container`, as a string; null before the first drawing. */
  function build(map, container, title) {
    var live = container.querySelector('svg.netmap-topology') || container.querySelector('svg');
    var content = live && live.querySelector('.netmap-content');
    if (!content) return null;
    var box = content.getBBox();
    var svg = copyOf(map, live);
    inline(live, svg, function (el) { return getComputedStyle(el); });
    var x = Math.floor(box.x - PAD);
    var y = Math.floor(box.y - PAD);
    var width = Math.ceil(box.width + 2 * PAD);
    var height = Math.ceil(box.height + 2 * PAD);
    svg.setAttribute('xmlns', SVG_NS);
    svg.setAttribute('viewBox', [x, y, width, height].join(' '));
    svg.setAttribute('width', Math.round(width * SCALE));
    svg.setAttribute('height', Math.round(height * SCALE));
    svg.removeAttribute('style');
    var drawing = svg.querySelector('.netmap-content');
    if (drawing) drawing.removeAttribute('transform'); // the whole map, not the view of the user
    var doc = svg.ownerDocument;
    var background = doc.createElementNS(SVG_NS, 'rect');
    background.setAttribute('x', x);
    background.setAttribute('y', y);
    background.setAttribute('width', width);
    background.setAttribute('height', height);
    background.setAttribute('fill', backgroundOf(live));
    var name = doc.createElementNS(SVG_NS, 'title');
    name.textContent = title;
    svg.insertBefore(background, svg.firstChild);
    svg.insertBefore(name, svg.firstChild);
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + new XMLSerializer().serializeToString(svg);
  }

  /* ---------- Draw.io (after containerlab-app 0.3.0) ----------

     An editable diagram for the documentation of a lab: a .drawio file (mxGraph XML) that
     draw.io / diagrams.net opens as it is. Each node is a shape of the Cisco library of draw.io
     by its NetMap type (router, switch, firewall, server, load balancer; any other icon is a
     rounded box) at its position on the map, its name under it; each link is an edge with the
     interface name at each end. Built from map.json and the positions on screen (the layout
     the user tidied): pure, no DOM, tested in tests/js/mapexport.test.mjs. */

  /* Shape size in graph units, the size NetMap draws a device at. */
  var NODE = 48;
  var SHAPES = {
    router: 'shape=mxgraph.cisco.routers.router;',
    switch: 'shape=mxgraph.cisco.switches.workgroup_switch;',
    firewall: 'shape=mxgraph.cisco.security.firewall;',
    server: 'shape=mxgraph.cisco.servers.fileserver;',
    'load-balancer': 'shape=mxgraph.cisco.misc.load_balancer;'
  };
  var SHAPE_STYLE = 'sketch=0;html=1;pointerEvents=1;dashed=0;fillColor=#036897;strokeColor=#ffffff;strokeWidth=2;verticalLabelPosition=bottom;verticalAlign=top;align=center;outlineConnect=0;fontSize=12;';
  var BOX_STYLE = 'rounded=1;whiteSpace=wrap;html=1;fillColor=#dae8fc;strokeColor=#6c8ebf;verticalLabelPosition=bottom;verticalAlign=top;fontSize=12;';
  var EDGE_STYLE = 'endArrow=none;html=1;rounded=0;strokeWidth=2;strokeColor=#64748b;';
  var END_STYLE = 'edgeLabel;html=1;align=center;verticalAlign=middle;resizable=0;points=[];fontSize=10;fontColor=#475569;';

  function xml(value) {
    return String(value == null ? '' : value)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }

  /* The .drawio text of `data` (map.json: devices and links), each device at `positions[id]`
     ({x, y}: the centre, as NetMap gives it) or else its own position. */
  function drawio(data, positions, title) {
    positions = positions || {};
    var cells = ['<mxCell id="0"/>', '<mxCell id="1" parent="0"/>'];
    var ids = {};
    (data.devices || []).forEach(function (device, i) {
      var id = 'n' + i;
      ids[device.id] = id;
      var p = positions[device.id] || device.position || { x: 0, y: 0 };
      var style = (SHAPES[device.type] ? SHAPE_STYLE + SHAPES[device.type] : BOX_STYLE);
      cells.push('<mxCell id="' + id + '" value="' + xml(device.name) + '" style="' + style + '" vertex="1" parent="1">'
        + '<mxGeometry x="' + Math.round(p.x - NODE / 2) + '" y="' + Math.round(p.y - NODE / 2) + '" width="' + NODE + '" height="' + NODE + '" as="geometry"/></mxCell>');
    });
    (data.links || []).forEach(function (link, i) {
      var source = ids[link.source && link.source.device];
      var target = ids[link.target && link.target.device];
      if (!source || !target) return;
      var id = 'l' + i;
      cells.push('<mxCell id="' + id + '" style="' + EDGE_STYLE + '" edge="1" parent="1" source="' + source + '" target="' + target + '">'
        + '<mxGeometry relative="1" as="geometry"/></mxCell>');
      // The interface names near each end (-0.7 and 0.7 along the edge).
      [[link.source, -0.7], [link.target, 0.7]].forEach(function (end, k) {
        if (!end[0] || !end[0].interface) return;
        cells.push('<mxCell id="' + id + (k ? 'b' : 'a') + '" value="' + xml(end[0].interface) + '" style="' + END_STYLE + '" vertex="1" connectable="0" parent="' + id + '">'
          + '<mxGeometry x="' + end[1] + '" relative="1" as="geometry"><mxPoint as="offset"/></mxGeometry></mxCell>');
      });
    });
    return '<?xml version="1.0" encoding="UTF-8"?>\n'
      + '<mxfile host="NetStudio"><diagram id="netstudio" name="' + xml(title) + '">'
      + '<mxGraphModel grid="1" gridSize="10" guides="1" tooltips="1" connect="1" arrows="1" fold="1" page="0" pageScale="1" math="0" shadow="0">'
      + '<root>' + cells.join('') + '</root></mxGraphModel></diagram></mxfile>\n';
  }

  window.NetStudioMapExport = { build: build, inline: inline, drawio: drawio, PROPS: PROPS };
})();
