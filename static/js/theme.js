/* Sets the theme before the first paint: the stored choice (`ar-theme` in localStorage),
   else the OS preference. Loaded synchronously in <head>, before the stylesheets. */
(function () {
  var stored = null;
  try { stored = localStorage.getItem('ar-theme'); } catch (e) { /* storage disabled */ }
  var dark = stored ? stored === 'dark' : window.matchMedia('(prefers-color-scheme: dark)').matches;
  document.documentElement.setAttribute('data-bs-theme', dark ? 'dark' : 'light');
  // Server-rendered widgets show their scripted form only with JavaScript (advanced select).
  document.documentElement.classList.add('js');
})();
