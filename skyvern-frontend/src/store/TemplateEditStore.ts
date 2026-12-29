import { create } from "zustand";

// The global agent whose owner opened it for editing; the editor clears it when it leaves that agent.
export const useTemplateEditStore = create<{
  workflowPermanentId: string | null;
}>(() => ({ workflowPermanentId: null }));
