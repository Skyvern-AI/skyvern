import { create } from "zustand";

// request changes on every ask, so asking again for the same trigger reopens it. A request naming an agent is
// taken only by that agent's Starts when section, since the Doc can show another agent's beside it.
export const useTriggerFocusStore = create<{
  triggerId: string | null;
  workflowPermanentId: string | null;
  request: number;
}>(() => ({ triggerId: null, workflowPermanentId: null, request: 0 }));
