/* Undo and redo of the studio (Ctrl+Z, Ctrl+Y or Ctrl+Shift+Z, the two toolbar buttons).

   The history keeps whole states of the topology (StudioModel.snapshot()): `current` is the
   state shown, `past` the states before it, `future` the states undone. Each step carries the
   label of the edit it undoes ("Undo: delete r3"). A new edit drops the future.

   A save starts a new history (reset): the save gives the new nodes and links their server
   ids, so a state from before it would recreate rows the server already has. `atSaved` says
   that the state shown is the saved one, so undoing back to it clears "Unsaved changes".

   No DOM: it runs under `node --test` (tests/js/studio-history.test.mjs). */

export const HISTORY_LIMIT = 50;

export class History {
  constructor(limit = HISTORY_LIMIT) {
    this.limit = limit;
    this.reset(null);
  }

  /* Start again from `state`. `saved`: the state is the one stored on the server (false for a
     draft put back after a reload: undoing never reaches a saved state then). */
  reset(state, { saved = true } = {}) {
    this.past = [];
    this.future = [];
    this.current = state;
    // The depth of `past` at which the saved state shows (the bottom of the history: a save
    // resets it); -1 when it cannot be reached (a draft, or dropped past the limit).
    this.savedAt = saved ? 0 : -1;
  }

  /* An edit made the topology `state`; `label` says what it was. */
  record(state, label) {
    if (this.current === null) {
      this.current = state;
      return;
    }
    this.past.push({ state: this.current, label });
    if (this.past.length > this.limit) {
      this.past.shift();
      if (this.savedAt >= 0) this.savedAt -= 1;
    }
    this.future = [];
    this.current = state;
  }

  /* The step undone ({state, label}): `state` is the topology to show. Null with nothing to
     undo. */
  undo() {
    const step = this.past.pop();
    if (!step) return null;
    this.future.push({ state: this.current, label: step.label });
    this.current = step.state;
    return step;
  }

  /* The step done again ({state, label}), or null. */
  redo() {
    const step = this.future.pop();
    if (!step) return null;
    this.past.push({ state: this.current, label: step.label });
    this.current = step.state;
    return step;
  }

  get canUndo() {
    return this.past.length > 0;
  }

  get canRedo() {
    return this.future.length > 0;
  }

  get undoLabel() {
    return this.canUndo ? this.past[this.past.length - 1].label : '';
  }

  get redoLabel() {
    return this.canRedo ? this.future[this.future.length - 1].label : '';
  }

  get atSaved() {
    return this.savedAt === this.past.length;
  }
}
