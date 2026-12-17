/* Resource charts: the host Overview tab and the lab Nodes tab.
   JavaScript because ApexCharts draws from data in the browser: a `.ns-usage` block names its
   JSON series (`data-usage-src`, apps/hosts/metrics/views/series.py) and holds one `[data-chart]`
   element per chart. The period comes from the range group the block is in
   (`[data-usage-group]`, else the block itself): its buttons (`button[data-range]`) load 1 h,
   24 h or 7 days for every block of the group, "Custom" opens a from / to form
   (`[data-usage-custom]`, the server checks the range). Colours, fonts and the light / dark
   switch come from AroloCharts (static/js/arolo-charts.js, design book).

   The server sends each chart ready (`charts` of the answer, apps/hosts/metrics/services/charts.py):
   its lines with their role, stacked or not, maximum, value format, lab total for the tooltip,
   the text of an empty chart; a custom period is checked by the server (its 400 message is
   shown). The page keeps the drawing: the colour, width and dash of each role, the value
   formats, and the time zone of the browser (the custom period is converted to UTC here, the
   form gets its default values here).

   The parts of a stacked chart (a lab's nodes) take one band
   each in its own colour (categoricalExtended, then the brand Dark Blue and Gray, then the same
   hues again with a dashed edge), the memory limit is a dashed line; a host draws the machine
   as a thick line in the second brand colour and one line per lab. The legend is under the
   chart, names only (the values are in the tooltip). `window.NetStudioUsage.seriesOf` is the
   pure part, tested in tests/js/usage-charts.test.mjs. */
(function () {
  'use strict';

  var KIB = 1024;

  function bytes(value) {
    if (typeof value !== 'number' || !isFinite(value)) return '';
    var units = ['B', 'KB', 'MB', 'GB', 'TB'];
    var i = 0;
    while (Math.abs(value) >= KIB && i < units.length - 1) { value /= KIB; i++; }
    return (i >= 3 ? parseFloat(value.toFixed(1)) : Math.round(value)) + ' ' + units[i];
  }

  function percent(value) {
    return typeof value === 'number' && isFinite(value) ? Math.round(value) + ' %' : '';
  }

  /* The value formats a chart names (`format`). */
  var FORMATS = { percent: percent, bytes: bytes };

  /* The ApexCharts series of a chart of the server and their look: the parts take the extended
     palette in order, dashed once it has gone round. */
  function seriesOf(chart, palette) {
    /* A stack has no total line: the brand colours 2 and 3 serve as parts 7 and 8. */
    var parts = (palette.categoricalExtended || palette.categorical).concat(chart.stacked ? palette.categorical.slice(1) : []);
    var out = { series: [], colors: [], widths: [], dashes: [], opacity: [], limits: {}, fixed: [] };
    var index = 0;
    chart.series.forEach(function (line) {
      var color = palette.blue;
      var width = 2;
      var dash = 0;
      if (line.role === 'part') {
        color = parts[index % parts.length];
        dash = index >= parts.length ? 5 : 0;
        width = 1.75;
        index++;
      } else if (line.role === 'total') {
        color = palette.categorical[1];
        width = 3;
      } else if (line.role === 'limit') {
        color = palette.fore;
        width = 1.5;
        dash = 6;
        out.limits[out.series.length] = line.limit;
      }
      out.series.push({ name: line.name, data: line.data });
      out.fixed.push(line.role !== 'part');
      out.colors.push(color);
      out.widths.push(width);
      out.dashes.push(dash);
      out.opacity.push(line.role === 'part' && chart.stacked ? 0.55 : line.role === 'limit' ? 0 : 1);
    });
    return out;
  }

  var TIME = { day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit' };

  function options(chart, data, height) {
    var format = FORMATS[chart.format] || String;
    var step = (data.step || 60) * 1000;
    var end = data.to || Date.now();
    var start = data.from || end - 3600e3;
    /* The lab total at each time, for the tooltip title of a stacked chart. */
    var totals = {};
    (chart.total || []).forEach(function (p) { totals[p[0]] = p[1]; });
    return function (palette) {
      var lines = seriesOf(chart, palette);
      return {
        chart: { type: chart.stacked ? 'area' : 'line', height: height, stacked: !!chart.stacked },
        series: lines.series,
        colors: lines.colors,
        stroke: { width: lines.widths, dashArray: lines.dashes, curve: 'straight' },
        fill: { type: 'solid', opacity: lines.opacity },
        legend: { show: true, showForSingleSeries: false, position: 'bottom', horizontalAlign: 'left', offsetY: 4 },
        xaxis: {
          type: 'datetime', min: start, max: end + (data.range === 'custom' ? 0 : step / 2),
          labels: { datetimeUTC: false, datetimeFormatter: { minute: 'HH:mm', hour: 'HH:mm', day: 'dd MMM' } }
        },
        yaxis: { min: 0, max: chart.max === null ? undefined : chart.max, tickAmount: 4, labels: { formatter: format } },
        tooltip: {
          x: {
            formatter: function (ms, at) {
              if (at && at.w) sortTooltip(at.w, at.dataPointIndex, lines.fixed);
              var when = new Date(ms).toLocaleString('en-GB', TIME);
              return chart.stacked && totals[ms] != null ? when + ' · total ' + format(totals[ms]) : when;
            }
          },
          y: {
            formatter: function (value, at) {
              var limit = at && lines.limits[at.seriesIndex];
              if (limit) return format(limit[at.dataPointIndex] ? limit[at.dataPointIndex][1] : null);
              return format(value);
            }
          }
        },
        noData: { text: chart.empty_message }
      };
    };
  }

  /* The CSS order of each line of the tooltip: the largest value first, the
     lines with no value after, the limit and total lines last in their own order. */
  function tooltipOrder(values, fixed) {
    var ranked = values.map(function (v, i) { return i; }).filter(function (i) { return !fixed[i]; });
    ranked.sort(function (a, b) {
      var va = values[a] == null ? -Infinity : values[a];
      var vb = values[b] == null ? -Infinity : values[b];
      return vb - va || a - b;
    });
    var order = [];
    ranked.forEach(function (i, rank) { order[i] = rank + 1; });
    values.forEach(function (v, i) { if (fixed[i]) order[i] = values.length + i + 1; });
    return order;
  }

  /* Puts the lines of the open tooltip of ``w`` in that order, once ApexCharts drew it. */
  function sortTooltip(w, index, fixed) {
    var root = w && w.globals && w.globals.dom && w.globals.dom.baseEl;
    if (!root || index == null || index < 0) return;
    var values = w.globals.series.map(function (data) { return data[index]; });
    var order = tooltipOrder(values, fixed);
    window.requestAnimationFrame(function () {
      root.querySelectorAll('.apexcharts-tooltip-series-group').forEach(function (group, i) {
        if (order[i] != null) group.style.order = order[i];
      });
    });
  }

  function destroy(el) {
    var registry = window.AroloCharts.registry;
    for (var i = registry.length - 1; i >= 0; i--) {
      if (registry[i].el === el || !document.body.contains(registry[i].el)) {
        registry[i].chart.destroy();
        registry.splice(i, 1);
      }
    }
  }

  function message(block, text) {
    block.querySelectorAll('[data-chart]').forEach(function (el) {
      destroy(el);
      el.classList.add('ns-chart-empty');
      el.textContent = text;
    });
  }

  function draw(block, data) {
    block.querySelectorAll('[data-chart]').forEach(function (el) {
      var chart = (data.charts || {})[el.getAttribute('data-chart')];
      if (!chart) return;
      destroy(el);
      el.textContent = '';
      var empty = !chart.series.length;
      el.classList.toggle('ns-chart-empty', empty);
      if (empty) { el.textContent = chart.empty_message; return; }
      window.AroloCharts.render(el, options(chart, data, parseInt(el.getAttribute('data-height'), 10) || 200));
    });
  }

  function groupOf(block) {
    return block.closest('[data-usage-group]') || block;
  }

  /* The query of the period of a group: ?range=, or ?from=&to= for a custom one. */
  function query(group) {
    var range = group.getAttribute('data-range') || '1h';
    if (range !== 'custom') return 'range=' + encodeURIComponent(range);
    return 'range=custom&from=' + encodeURIComponent(group.getAttribute('data-from') || '') +
      '&to=' + encodeURIComponent(group.getAttribute('data-to') || '');
  }

  function load(block) {
    var src = block.getAttribute('data-usage-src');
    var url = src + (src.indexOf('?') < 0 ? '?' : '&') + query(groupOf(block));
    fetch(url, { credentials: 'same-origin', headers: { Accept: 'application/json' } })
      .then(function (response) {
        return response.json().catch(function () { return {}; }).then(function (body) {
          if (response.status === 400 && body.error) throw new Error(body.error);
          if (!response.ok) throw new Error('The history could not be loaded.');
          return body;
        });
      })
      .then(function (data) { draw(block, data); })
      .catch(function (error) { message(block, error.message || 'The history could not be loaded.'); });
  }

  /* A date for <input type="datetime-local">, in the time zone of the browser. */
  function localInput(ms) {
    var d = new Date(ms - new Date(ms).getTimezoneOffset() * 60000);
    return d.toISOString().slice(0, 16);
  }

  /* The ISO time in UTC of a datetime-local value, "" when it is not a date. */
  function isoOf(value) {
    var date = new Date(value);
    return isNaN(date) ? '' : date.toISOString();
  }

  function blocksOf(group) {
    var blocks = group.matches('[data-usage-src]') ? [group] : [];
    group.querySelectorAll('[data-usage-src]').forEach(function (b) { blocks.push(b); });
    return blocks;
  }

  function setRange(group, button) {
    group.querySelectorAll('button[data-range]').forEach(function (b) {
      b.classList.toggle('active', b === button);
      b.setAttribute('aria-checked', b === button ? 'true' : 'false');
    });
  }

  function bindGroup(group) {
    if (group.hasAttribute('data-usage-ready')) return;
    group.setAttribute('data-usage-ready', '');
    var form = group.querySelector('[data-usage-custom]');
    group.querySelectorAll('button[data-range]').forEach(function (button) {
      button.addEventListener('click', function () {
        var range = button.getAttribute('data-range');
        if (range === 'custom') {
          if (!form) return;
          var now = Date.now();
          var from = form.querySelector('[name="from"]');
          var to = form.querySelector('[name="to"]');
          from.max = to.max = localInput(now);
          from.min = to.min = localInput(now - 7 * 86400e3);
          if (!from.value) from.value = localInput(now - 6 * 3600e3);
          if (!to.value) to.value = localInput(now);
          setRange(group, button);
          form.hidden = false;
          from.focus();
          return;
        }
        if (form) form.hidden = true;
        setRange(group, button);
        group.setAttribute('data-range', range);
        blocksOf(group).forEach(load);
      });
    });
    if (form) {
      form.addEventListener('submit', function (event) {
        event.preventDefault();
        /* The local time of the form in UTC (the time zone is the browser's); a field that is
           not a date goes empty and the server says what is missing. */
        group.setAttribute('data-range', 'custom');
        group.setAttribute('data-from', isoOf(form.querySelector('[name="from"]').value));
        group.setAttribute('data-to', isoOf(form.querySelector('[name="to"]').value));
        blocksOf(group).forEach(load);
      });
    }
  }

  function init(root) {
    if (!window.AroloCharts || !root.querySelectorAll) return;
    var blocks = root.matches && root.matches('[data-usage-src]') ? [root] : [];
    root.querySelectorAll('[data-usage-src]').forEach(function (b) { blocks.push(b); });
    blocks.forEach(function (block) {
      if (block.hasAttribute('data-usage-loaded')) return;
      block.setAttribute('data-usage-loaded', '');
      bindGroup(groupOf(block));
      load(block);
    });
  }

  window.NetStudioUsage = { seriesOf: seriesOf, tooltipOrder: tooltipOrder };
  if (typeof document === 'undefined' || !document.addEventListener) return;
  document.addEventListener('DOMContentLoaded', function () {
    init(document);
    // Tabs swap their content with htmx: charts of a new tab start, detached ones go.
    document.body.addEventListener('htmx:load', function (event) { init(event.detail.elt); });
  });
})();
