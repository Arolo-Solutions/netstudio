/* ==================================================================
   arolo-charts.js - ApexCharts theme for Arolo apps.
   Requires apexcharts.min.js loaded first.

   Usage:
     AroloCharts.render(el, { chart:{type:'line', height:260}, series:[...] });
   Options are merged over the Arolo base (fonts, grid, palette, tooltip).
   Charts re-theme automatically when <html data-bs-theme> changes.

   Colours come from Arolo-brand-guideline.pdf: the default categorical
   set is the brand triad (Blue, Dark Blue, Gray 500), status colours are
   the guideline's Rose / Green / Amber, sequential and diverging ramps
   run between guideline colours. `categoricalExtended` steps outside the
   guideline and exists only for charts with 4 to 6 series; it passed the
   dataviz six-check validator (CVD separation, contrast) on both surfaces.
   Hues are assigned in fixed order: series 1 is always Arolo Blue. Status
   colours are never used as a categorical slot.
   ================================================================== */
(function (global) {
    'use strict';

    var PALETTE = {
        light: {
            /* Brand triad (guideline colours only): Blue, Dark Blue, Gray 500.
               Enough for the usual two or three series. */
            categorical: ['#3B82F6', '#172754', '#71717A'],
            /* Extended set, outside the guideline, only when a chart truly
               needs 4 to 6 series. Validated for CVD separation on white. */
            categoricalExtended: ['#3B82F6', '#0EA5A4', '#EA580C', '#7C3AED', '#DB2777', '#65A30D'],
            /* Light Blue to Dark Blue, intermediate steps interpolated. */
            sequential: ['#EFF6FF', '#B9D3FB', '#3B82F6', '#2957B5', '#172754'],
            /* Blue pole, Gray 200 midpoint, Amber pole (guideline). */
            diverging: ['#172754', '#3B82F6', '#E4E4E7', '#FBBF24', '#DC8A00'],
            status: { ok: '#22C55E', warn: '#FBBF24', bad: '#F43F5E', info: '#3B82F6', muted: '#A1A1AA' },
            navy: '#172754', blue: '#3B82F6', ice: '#DBEAFE',
            fore: '#71717A', ink: '#18181B', grid: '#F4F4F5', axis: '#E4E4E7', surface: '#FFFFFF'
        },
        dark: {
            /* Same slots on Gray 800: Dark Blue is unreadable there, so slot 2
               becomes Gray 300 and slot 3 Gray 500. */
            categorical: ['#3B82F6', '#D4D4D8', '#71717A'],
            categoricalExtended: ['#4F8FF7', '#0F9F91', '#E8640A', '#9268F5', '#EC4899', '#66AA10'],
            sequential: ['#172754', '#2957B5', '#3B82F6', '#B9D3FB', '#EFF6FF'],
            diverging: ['#B9D3FB', '#3B82F6', '#52525B', '#FBBF24', '#DC8A00'],
            status: { ok: '#22C55E', warn: '#FBBF24', bad: '#F43F5E', info: '#3B82F6', muted: '#71717A' },
            navy: '#172754', blue: '#3B82F6', ice: '#172754',
            fore: '#A1A1AA', ink: '#FAFAFA', grid: '#3F3F46', axis: '#52525B', surface: '#27272A'
        }
    };

    var FONT = "'Poppins', system-ui, -apple-system, 'Segoe UI', sans-serif";
    var MONO = "'JetBrains Mono', ui-monospace, Menlo, Consolas, monospace";

    function mode() {
        return document.documentElement.getAttribute('data-bs-theme') === 'dark' ? 'dark' : 'light';
    }
    function reducedMotion() {
        return global.matchMedia && global.matchMedia('(prefers-reduced-motion: reduce)').matches;
    }

    /* Number formatters shared by axes and tooltips. A formatter also lands on the
       category axis of a horizontal bar chart, where the value is a label and not a
       number: anything that is not a finite number is handed back untouched. */
    function num(v) { return typeof v === 'number' && isFinite(v); }
    var fmt = {
        eur: function (v) { return num(v) ? '€' + v.toLocaleString('en-GB', { maximumFractionDigits: 0 }) : (v == null ? '' : v); },
        eurK: function (v) { if (!num(v)) return v == null ? '' : v; var a = Math.abs(v); return (v < 0 ? '-' : '') + '€' + (a >= 1e6 ? (a / 1e6).toFixed(1) + 'M' : a >= 1e3 ? Math.round(a / 1e3) + 'k' : Math.round(a)); },
        int: function (v) { return num(v) ? Math.round(v).toLocaleString('en-GB') : (v == null ? '' : v); },
        pct: function (v) { return num(v) ? Math.round(v) + '%' : (v == null ? '' : v); },
        compact: function (v) { if (!num(v)) return v == null ? '' : v; var a = Math.abs(v); return (v < 0 ? '-' : '') + (a >= 1e6 ? (a / 1e6).toFixed(1) + 'M' : a >= 1e3 ? (a / 1e3).toFixed(a >= 1e4 ? 0 : 1) + 'k' : Math.round(a)); }
    };

    /* The base every chart starts from. Thin marks, recessive grid, no
       toolbar, legend top-left, crosshair tooltip. */
    function base(m) {
        var p = PALETTE[m];
        return {
            chart: {
                fontFamily: FONT, foreColor: p.fore, background: 'transparent',
                toolbar: { show: false }, zoom: { enabled: false },
                animations: { enabled: !reducedMotion(), speed: 500, animateGradually: { enabled: false }, dynamicAnimation: { enabled: true, speed: 250 } },
                parentHeightOffset: 0, redrawOnParentResize: true
            },
            colors: p.categorical,
            theme: { mode: m },
            stroke: { width: 2, curve: 'straight', lineCap: 'round' },
            dataLabels: { enabled: false },
            grid: { borderColor: p.grid, strokeDashArray: 0, xaxis: { lines: { show: false } }, yaxis: { lines: { show: true } }, padding: { left: 4, right: 8 } },
            markers: { size: 0, strokeWidth: 2, strokeColors: p.surface, hover: { size: 5 } },
            xaxis: { axisBorder: { show: false }, axisTicks: { show: false }, tooltip: { enabled: false }, labels: { style: { fontSize: '11px', colors: p.fore } }, crosshairs: { stroke: { color: p.axis, width: 1, dashArray: 0 } } },
            yaxis: { labels: { style: { fontSize: '11px', colors: p.fore }, formatter: fmt.compact }, tickAmount: 4 },
            legend: { position: 'top', horizontalAlign: 'left', fontSize: '12px', offsetY: -4, markers: { size: 5, shape: 'circle', strokeWidth: 0 }, itemMargin: { horizontal: 10, vertical: 2 } },
            tooltip: { theme: m, style: { fontSize: '12px', fontFamily: FONT }, x: { show: true }, marker: { show: true }, shared: true, intersect: false },
            states: { hover: { filter: { type: 'none' } }, active: { filter: { type: 'none' } } },
            plotOptions: {
                bar: { borderRadius: 4, borderRadiusApplication: 'end', columnWidth: '55%', barHeight: '60%' },
                pie: { donut: { size: '72%', labels: { show: false } }, expandOnClick: false },
                radialBar: { hollow: { size: '62%' }, track: { background: p.grid, strokeWidth: '100%' }, dataLabels: { name: { show: false }, value: { show: true, fontSize: '18px', fontFamily: MONO, fontWeight: 500, color: p.ink, offsetY: 6, formatter: fmt.pct } } },
                heatmap: { radius: 3, enableShades: false, useFillColorAsStroke: false }
            }
        };
    }

    function clone(v) {
        if (Array.isArray(v)) return v.map(clone);
        if (v && typeof v === 'object' && Object.getPrototypeOf(v) === Object.prototype) {
            var o = {}; for (var k in v) if (Object.prototype.hasOwnProperty.call(v, k)) o[k] = clone(v[k]); return o;
        }
        return v; /* primitives, functions, DOM nodes: by reference */
    }

    function deepMerge(target, src) {
        for (var k in src) {
            if (!Object.prototype.hasOwnProperty.call(src, k)) continue;
            var v = src[k];
            if (v && typeof v === 'object' && !Array.isArray(v) && target[k] && typeof target[k] === 'object' && !Array.isArray(target[k])) {
                deepMerge(target[k], v);
            } else {
                target[k] = v;
            }
        }
        return target;
    }

    var registry = [];

    /* opts may be a plain options object or a function(palette, mode) -> options,
       so a chart can pick palette roles (status, sequential) per theme. */
    function build(m, opts) {
        var o = typeof opts === 'function' ? opts(PALETTE[m], m) : opts;
        return deepMerge(base(m), clone(o));
    }

    function render(el, opts) {
        if (typeof el === 'string') el = document.querySelector(el);
        if (!el || !global.ApexCharts) return null;
        var m = mode();
        var chart = new global.ApexCharts(el, build(m, opts));
        chart.render();
        registry.push({ el: el, opts: opts, chart: chart });
        return chart;
    }

    /* Sparkline: a bare area line, no axes, no grid, for KPI tiles. */
    function sparkline(el, data, opt) {
        opt = opt || {};
        return render(el, function (p) {
            var color = opt.status ? p.status[opt.status] : (opt.color || p.blue);
            return {
                chart: { type: 'area', height: opt.height || 36, width: opt.width || 90, sparkline: { enabled: true } },
                series: [{ name: opt.name || '', data: data }],
                colors: [color],
                stroke: { width: 1.5, curve: 'smooth' },
                fill: { type: 'solid', opacity: .14 },
                /* sparkline:true hides the chrome, but the base's own axis and grid
                   options are merged after it and would draw labels again. */
                grid: { show: false, padding: { top: 0, right: 0, bottom: 0, left: 0 } },
                xaxis: { labels: { show: false }, axisBorder: { show: false }, axisTicks: { show: false }, crosshairs: { show: false } },
                yaxis: { labels: { show: false }, tickAmount: undefined },
                tooltip: { enabled: opt.tooltip !== false, fixed: { enabled: false }, x: { show: false }, y: { title: { formatter: function () { return opt.name || ''; } }, formatter: opt.formatter || fmt.compact }, marker: { show: false } },
                markers: { size: 0 }
            };
        });
    }

    function retheme() {
        var m = mode();
        registry.forEach(function (r) {
            r.chart.updateOptions(build(m, r.opts), false, true);
        });
    }

    if (global.MutationObserver) {
        new MutationObserver(function (muts) {
            for (var i = 0; i < muts.length; i++) if (muts[i].attributeName === 'data-bs-theme') { retheme(); break; }
        }).observe(document.documentElement, { attributes: true });
    }

    global.AroloCharts = { palette: PALETTE, fmt: fmt, base: base, render: render, sparkline: sparkline, retheme: retheme, mode: mode, registry: registry };
})(window);
