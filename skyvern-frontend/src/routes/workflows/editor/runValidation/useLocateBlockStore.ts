import { create } from "zustand";

// Fulfilled by FlowRenderer under its pan-constraint guard, so locate works in pan-locked browser/debug mode.
type LocateRequest = {
  nodeId: string;
  // A moved target must reach its parent through asynchronous layout before Locate consumes it.
  expectedParentId?: string;
  // The Doc keeps a step's fields, its account picker included, in a panel that Locate leaves closed.
  openSettings?: boolean;
  // Bumped per request so locating the same block twice still re-fires the effect.
  nonce: number;
};

type LocateBlockStore = {
  request: LocateRequest | null;
  requestLocate: (
    nodeId: string,
    options?: Pick<LocateRequest, "expectedParentId" | "openSettings">,
  ) => void;
  clearLocate: () => void;
  // Set once the located block has been revealed + panned into view; drives a
  // one-shot glow on the target so the eye lands on it. Cleared on a timer.
  pulseNodeId: string | null;
  startPulse: (nodeId: string) => void;
  clearPulse: () => void;
};

export const useLocateBlockStore = create<LocateBlockStore>((set, get) => ({
  request: null,
  requestLocate: (nodeId, options) =>
    set({
      request: {
        ...options,
        nodeId,
        nonce: (get().request?.nonce ?? 0) + 1,
      },
    }),
  clearLocate: () => set({ request: null }),
  pulseNodeId: null,
  startPulse: (nodeId) => set({ pulseNodeId: nodeId }),
  clearPulse: () => set({ pulseNodeId: null }),
}));
