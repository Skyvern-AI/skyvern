import { create } from "zustand";

// The global agent whose owner confirmed the edit; the editor clears it when it leaves that agent.
export const useTemplateEditStore = create<{
  workflowPermanentId: string | null;
}>(() => ({ workflowPermanentId: null }));
