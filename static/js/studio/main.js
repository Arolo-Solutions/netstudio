/* Entry point of the cabling studio: reads the JSON the page embeds (lab topology,
   templates, configuration) and starts the editor. Loaded as an ES module, no build. */

import { StudioModel } from './model.js';
import { Editor } from './editor.js';

function embedded(id) {
  return JSON.parse(document.getElementById(id).textContent);
}

const config = embedded('studio-config');
const model = new StudioModel(embedded('studio-topology'), embedded('studio-templates'), config.name_prefix, embedded('studio-stacks'));

/* `window.studio` lets the browser checks (tests/ui/) read the in-memory topology. */
window.studio = new Editor(model, config, window.NetMap.NetMap);
