import { create } from "zustand";

// "timeline" is the Overview tab; the value stays so ?view=timeline links keep working.
export type RunPaneView = "timeline" | "inputs" | "outputs" | "api" | "results";

export type ResultsPick = {
  scope: string;
  runId: string;
  field: ReadonlyArray<string> | null;
};

/**
 * Which body view the studio's Overview pane shows. Lives in a store because
 * the toggles render in the pane header (StudioShell) while the body is
 * RunView; both stay in sync without prop-drilling through the shell.
 */
type RunPaneViewState = {
  view: RunPaneView;
  // The run and number picked in Results, which unmounts when another tab opens.
  // `scope` names the organization and workflow they belong to.
  resultsPick: ResultsPick | null;
  setView: (view: RunPaneView) => void;
  setResultsPick: (pick: ResultsPick) => void;
  reset: () => void;
};

export const useRunPaneViewStore = create<RunPaneViewState>((set) => ({
  view: "timeline",
  resultsPick: null,
  setView: (view) => set({ view }),
  setResultsPick: (resultsPick) => set({ resultsPick }),
  reset: () => set({ view: "timeline" }),
}));
