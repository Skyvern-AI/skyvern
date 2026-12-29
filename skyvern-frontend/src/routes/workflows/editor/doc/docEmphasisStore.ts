import { create } from "zustand";

// The step the person last clicked or focused in the Doc; under the "summary" emphasis it is the one step shown at
// full strength.
export const useDocEmphasisStore = create<{
  stepId: string | null;
  setStepId: (stepId: string | null) => void;
}>()((set) => ({
  stepId: null,
  setStepId: (stepId) => set({ stepId }),
}));
