import { create } from "zustand";

// The ids of the triggers Ember created in the open chat, read by the Doc to mark the ones still waiting on the user.
export const useEmberCreatedTriggersStore = create<{
  ids: ReadonlyArray<string>;
}>(() => ({ ids: [] }));
