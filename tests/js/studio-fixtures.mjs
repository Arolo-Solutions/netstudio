// Test data of the studio unit tests: a template as the server sends it
// (labs.services.studio.template_data), from the few fields a test names. The lists the server
// computes (interfaces, image choices, "Boots with", the node a drop creates) are written out
// plainly here: their rules are tested on the server (apps/labs/tests/test_studio_lists.py).

export function serverTemplate(t) {
  const start = t.if_start ?? 1;
  const interfaces = [];
  for (let n = start; n < start + t.if_max; n += 1) interfaces.push(t.if_pattern.replace('{n}', String(n)));
  const app = t.category === 'app';
  return {
    ...t,
    interfaces,
    mgmt_always: !app,
    image_choices: [t.default_image],
    keeps_configs: !app,
    startup: app
      ? { options: [{ value: 'latest', label: 'Template default' }], help: 'Apps keep no saved configuration.', fixed: true }
      : { options: [{ value: 'latest', label: 'Latest saved version' }, { value: 'template', label: 'Template default' }], help: null, fixed: false },
    new_node: {
      template: t.slug, image_reference: t.default_image, label: '', icon: '', cpu: t.cpu,
      memory_mb: t.memory_mb, env: { ...(t.env || {}) }, exec: [], type: '',
      credentials: { username: '', password: '' }, license: null, entrypoint: '', cmd: '',
      startup_delay: 0, stages: {}, enforce_startup_config: false, suppress_startup_config: false,
      advanced: {}, files: [], startup_choice: 'latest', startup_version: null, mgmt_on: true,
      mgmt_mode: 'auto', mgmt_ipv4: null,
      forwards: (t.forwards || []).map((f) => ({ node_port: f.port, protocol: f.protocol, host_port: null, description: f.description })),
      volumes: app ? (t.volumes || []).map((v) => ({ name: v.name, path: v.path })) : [],
    },
  };
}
