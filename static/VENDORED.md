# Vendored front-end files

Copied as is, never edited. To update a file: download the new version from the
source below, keep the version in the file name (libraries), update this table and the license
text in `THIRD_PARTY_LICENSES.txt` in the same commit.

| File | Version | License | Source | sha256 (first 16) |
|---|---|---|---|---|
| `css/arolo-fonts.css` | design book, 2026-10-22 | Apache-2.0 (Arolo Solutions) | Arolo design book (private), `arolo/css/arolo-fonts.css` | `128a12347b2fcff5` |
| `css/arolo-ui.css` | design book, 2026-11-09 | Apache-2.0 (Arolo Solutions) | Arolo design book (private), `arolo/css/arolo-ui.css` (form fields set `background-color`, so the select chevron shows) | `b4915d05cf960727` |
| `css/arolo-shell.css` | design book, 2026-10-22 | Apache-2.0 (Arolo Solutions) | Arolo design book (private), `arolo/css/arolo-shell.css` | `e383428678af50e4` |
| `fonts/*.woff2` | design book, 2026-10-22 | OFL-1.1 | Arolo design book (private), `arolo/fonts/` | |
| `img/arolo-logo/*.svg` | design book, 2026-10-22 | Arolo Solutions trademark (NOTICE) | Arolo design book (private), `assets/arolo-logo/` | |
| `img/netbox-logo/netbox-icon.svg` | NetBox v4.7.6, 2026-12-08 | Apache-2.0 | `netbox/project-static/img/netbox_icon.svg` of https://github.com/netbox-community/netbox at tag `v4.7.6` (Apache-2.0): the logo of the NetBox stack; `img/netmap/stack-netbox.svg` is the same file with `width` and `height` 40 | `a80e71eca8315be1` |
| `img/infrahub-logo/infrahub-icon.svg` | Infrahub 1.12.5, 2026-12-08 | Apache-2.0 | `docs/static/img/infrahub-logo.svg` of https://github.com/opsmill/infrahub at tag `infrahub-v1.12.5` (Apache-2.0): the logo of the Infrahub stack; `img/netmap/stack-infrahub.svg` is a flat copy (solid colors, no mask, gradient or id) | `a98e252e6e829a68` |
| `img/arolo-sprite.svg` | design book, 2026-10-22 | Apache-2.0 (Arolo Solutions) | Arolo design book (private), the `SPRITE` string of `arolo/book/book.js` (71 icons) | `8ae79290091a7bf9` (first line: source comment without the private URL) |
| `img/netstudio-sprite.svg` | Lucide, 2026-10-22 | ISC | the Lucide icons NetStudio uses that the book lacks (17), plus Lucide `undo-2` and `redo-2` as `undo` and `redo` (studio, 2026-11-09). To move into the book, then delete here | `21cfdd0a23e23af8` |
| `css/bootstrap.css` | 5.3.3 | MIT | `css/bootstrap.min.css` of https://github.com/twbs/bootstrap/releases/download/v5.3.3/bootstrap-5.3.3-dist.zip (version of the design book) | `3c8f27e6009ccfd7` |
| `libs/htmx-2.0.7.min.js` | 2.0.7 | 0BSD | https://unpkg.com/htmx.org@2.0.7/dist/htmx.min.js (download link of htmx.org) | `60231ae6ba9db382` |
| `libs/idiomorph-ext-0.7.3.min.js` | 0.7.3 | 0BSD | https://unpkg.com/idiomorph@0.7.3/dist/idiomorph-ext.min.js (the htmx `morph` extension): the polls that redraw a log patch the page instead of replacing it, so open menus, the scroll and the log stay | `1589f425608653a8` |
| `libs/_hyperscript-0.9.14.min.js` | 0.9.14 | BSD-2-Clause | https://unpkg.com/hyperscript.org@0.9.14/dist/_hyperscript.min.js (download link of hyperscript.org) | `3e834a3ffc0334fe` |
| `libs/d3-7.9.0.min.js` | 7.9.0 | ISC | https://cdn.jsdelivr.net/npm/d3@7.9.0/dist/d3.min.js (d3js.org, and the version NetMap builds against) | `f2094bbf6141b359` |
| `libs/apexcharts-3.54.1.min.js` | 3.54.1 | MIT | https://cdn.jsdelivr.net/npm/apexcharts@3.54.1/dist/apexcharts.min.js (identical to `libs/apexcharts/apexcharts.min.js` of the design book) | `56fb1229fe77c8cc` |
| `js/arolo-charts.js` | design book, 2026-11-02 | Apache-2.0 (Arolo Solutions) | Arolo design book (private), `arolo/js/arolo-charts.js` (ApexCharts theme: palette, fonts, light / dark) | `5895e89c8f855292` |
| `libs/xterm-5.5.0.min.js`, `libs/xterm-5.5.0.css` | 5.5.0 | MIT | `lib/xterm.js` and `css/xterm.css` of https://cdn.jsdelivr.net/npm/@xterm/xterm@5.5.0/ (npm `@xterm/xterm`, MIT): the web terminal of the nodes | `1f991ac3b4b283eb` (`.js`), `ba8e698566948898` (`.css`) |
| `libs/xterm-addon-fit-0.10.0.min.js` | 0.10.0 | MIT | `lib/addon-fit.js` of https://cdn.jsdelivr.net/npm/@xterm/addon-fit@0.10.0/ (npm `@xterm/addon-fit`, MIT, the release that goes with xterm 5.5.0): fits the terminal to its panel | `bdaefa370b1bfc42` |
| `libs/netmap-7de6e9d.js`, `.css` | NetMap commit `7de6e9d` (main) | BSD-3-Clause | `dist/netmap.js` and `dist/netmap.css` of NetMap.js at that commit (internal repository; first public release `v1.1.0` at https://github.com/Arolo-Solutions/netmap-js, same `dist/`) (`make build`), BSD-3-Clause: `NetMap.registerIcon` (custom icons for devices and groups), groups collapsed into one icon (the stack instances), a `status` on groups drawn as the status dot of a device on a folded group, `updateGroup`, `panTo` (moves the view so a device, a link or a point is visible beside an overlay), and the Topology Engine additions: several path highlights with their own style, nested and overlapping groups, pruned and excluded states, annotations, link kinds with a legend, metric labels placed without overlap | `0ea921abee99f791` (`.js`), `ae33eee1ac665d09` (`.css`) |

The design files dated 2026-10-22 are the design book as published on that date.
