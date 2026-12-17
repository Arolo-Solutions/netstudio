/* Template form: picking a kind or a category posts the form to the server
   (templates:refill), which fills the fields from them and swaps them back, except the
   fields the user changed. This script only notes those in the hidden `touched` input and drops
   their "kind" mark at once; every rule is on the server
   (apps/catalog/services/template_refill.py). */
const form = document.getElementById('template-form');

function record(event) {
  const name = event.target.name;
  if (!name || name === 'kind' || name === 'touched' || !form.elements.touched) return;
  const touched = form.elements.touched.value.split(',').filter(Boolean);
  if (!touched.includes(name)) form.elements.touched.value = touched.concat(name).join(',');
  const label = event.target.id && form.querySelector(`label[for="${event.target.id}"]`);
  label?.querySelector('.ct-kind-mark')?.remove();
}

if (form) {
  form.addEventListener('input', record);
  form.addEventListener('change', record);
}
