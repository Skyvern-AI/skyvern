import { create } from "zustand";

export const useRequiredAttemptStore = create<{
  attempts: number;
  attempt: () => void;
  touched: ReadonlySet<string>;
  touch: (key: string) => void;
}>((set) => ({
  attempts: 0,
  attempt: () => set((state) => ({ attempts: state.attempts + 1 })),
  touched: new Set(),
  touch: (key) =>
    set((state) => ({ touched: new Set(state.touched).add(key) })),
}));

const actionAttempts = new Map<
  string,
  { actionId: string; attempts: number; version: number }
>();

export function requiredActionState(nodeId: string, actionId: string) {
  const previous = actionAttempts.get(nodeId);
  if (previous?.actionId === actionId) return previous;
  const current = {
    actionId,
    attempts: useRequiredAttemptStore.getState().attempts,
    version: (previous?.version ?? 0) + 1,
  };
  actionAttempts.set(nodeId, current);
  return current;
}
