import { create } from "zustand";
import { createJSONStorage, persist } from "zustand/middleware";

const LIMIT = 200;
const STORAGE_KEY = "skyvern.nextStepCards";

type ShownCard = Readonly<{
  chatId: string;
  turnId: string;
  // The run group that the person started from the card, and the inputs that a pasted list filled.
  groupId?: string;
  columns?: ReadonlyArray<string>;
}>;

// The next-step card shows once for each agent. The server keeps no record of it, so this browser remembers the turn
// that it stands under.
export const useNextStepStore = create<{
  shown: Readonly<Record<string, ShownCard>>;
  // The tests whose output the person saw when they accepted the draft.
  confirmedRuns: ReadonlyArray<string>;
  remember: (workflowPermanentId: string, card: ShownCard) => void;
  confirmRun: (runId: string) => void;
}>()(
  persist(
    (set, get) => ({
      shown: {},
      confirmedRuns: [],
      remember: (workflowPermanentId, card) =>
        set({
          shown: Object.fromEntries(
            Object.entries({
              ...get().shown,
              [workflowPermanentId]: card,
            }).slice(-LIMIT),
          ),
        }),
      confirmRun: (runId) =>
        set({
          confirmedRuns: [
            ...get().confirmedRuns.filter((id) => id !== runId),
            runId,
          ].slice(-LIMIT),
        }),
    }),
    {
      name: STORAGE_KEY,
      storage: createJSONStorage(() => {
        const storage = localStorage;
        return {
          getItem: (key) => storage.getItem(key),
          removeItem: (key) => storage.removeItem(key),
          setItem: (key, value) => {
            try {
              storage.setItem(key, value);
            } catch {
              // Keep the card in memory if the browser has no space left.
            }
          },
        };
      }),
      partialize: ({ shown, confirmedRuns }) => ({ shown, confirmedRuns }),
    },
  ),
);

if (typeof window !== "undefined") {
  window.addEventListener("storage", (event) => {
    if (event.key === STORAGE_KEY) {
      void useNextStepStore.persist.rehydrate();
    }
  });
}
