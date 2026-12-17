/* NetMap icons added by NetStudio, read from the JSON script `template-icons` written by
   {% template_icons %} ({"<name>": "<svg ...>"}): the built-in stack icons (`stack-<logo>`,
   `stack-database`, `stack-pc`, static/img/netmap/) and the custom icons of the templates
   (`tpl-<slug>`, cleaned at upload by apps/catalog/services/icons.py). Each is registered under
   its name, which the nodes carry as type (Template.map_icon, Stack.map_icon). Loaded after
   NetMap, before the map. */
(function () {
  'use strict';
  if (!window.NetMap || typeof window.NetMap.registerIcon !== 'function') return;
  var el = document.getElementById('template-icons');
  if (!el) return;
  var found;
  try {
    found = JSON.parse(el.textContent);
  } catch (e) {
    return;
  }
  Object.keys(found).forEach(function (name) {
    try {
      window.NetMap.registerIcon(name, found[name]);
    } catch (e) {
      /* An icon NetMap refuses is drawn as `unknown`: the others still register. */
      console.warn('NetStudio: icon ' + name + ' not registered: ' + e.message);
    }
  });
})();
