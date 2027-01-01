import { create } from "zustand";

import { type EmberDemonstrationInsertion } from "@/routes/workflows/ember/emberTypes";

export function noteDemonstrationStartFailed() {
  useRecordingLauncherStore.setState((state) => ({
    demonstrationStartFailures: state.demonstrationStartFailures + 1,
  }));
}

export type StartDemonstrationOptions = {
  insertion?: EmberDemonstrationInsertion;
  // The Doc stays open beside the Browser; the canvas steps aside for it.
  keepEditor?: boolean;
  // The editor's browser was just prepared for this demonstration (earlier blocks ran in it), so it is not moved.
  keepBrowser?: boolean;
};

// What the Doc draws at the insertion point while a recording is open.
export type DemonstrationStatus = {
  phase: "recording" | "stopped";
  actionCount: number;
  interrupted: boolean;
  insertion: EmberDemonstrationInsertion | null;
};

type RecordingLauncherState = {
  startDemonstration: ((options?: StartDemonstrationOptions) => void) | null;
  // The server's reason when it records no demonstrations here at all. Without one, a start may only have to wait.
  demonstrationUnavailableReason: string | undefined;
  setStartDemonstration: (
    launcher: ((options?: StartDemonstrationOptions) => void) | null,
    unavailableReason?: string,
  ) => void;
  // Counts starts that were refused or failed before a recording opened, so a caller waiting on one can stop waiting.
  demonstrationStartFailures: number;
  demonstrationBrowserSessionId: string | null;
  demonstrationRecordingBrowserSessionId: string | null;
  navigateDemonstration: ((url: string) => void) | null;
  demonstration: DemonstrationStatus | null;
};

export const useRecordingLauncherStore = create<RecordingLauncherState>(
  (set) => ({
    startDemonstration: null,
    demonstrationUnavailableReason: undefined,
    setStartDemonstration: (
      startDemonstration,
      demonstrationUnavailableReason,
    ) => set({ startDemonstration, demonstrationUnavailableReason }),
    demonstrationStartFailures: 0,
    demonstrationBrowserSessionId: null,
    demonstrationRecordingBrowserSessionId: null,
    navigateDemonstration: null,
    demonstration: null,
  }),
);
