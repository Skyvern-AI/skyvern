import { create } from "zustand";

import type { StreamState } from "@/routes/streaming/streamState";

// "auto" follows the run-aware machine in studio/browserPaneView.ts; the header
// pills pin an explicit view until the next timeline selection or run change.
export type BrowserPaneViewIntent =
  | "auto"
  | "result"
  | "code"
  | "live"
  | "recording"
  | "screenshots";

/**
 * Bridges the studio's single live-browser stream and the Browser pane's chrome:
 * the stream publishes its URL here; the header drives a reconnect back into it
 * and holds the pane's Live/Recording/Screenshots view intent.
 */
type StudioBrowserState = {
  streamUrl: string | null;
  debugStream: { browserSessionId: string | null; state: StreamState } | null;
  // The debug stream lost its connection before showing a frame and is dialling again.
  debugReconnecting: boolean;
  setDebugReconnecting: (reconnecting: boolean) => void;
  // The latest run's own stream, when it runs outside the debug session. Not
  // cleared by reset(): that follows the debug session, and a live run stream
  // doesn't re-emit.
  runStream: { workflowRunId: string; state: StreamState } | null;
  hasUnseenActivity: boolean;
  reloadNonce: number;
  view: BrowserPaneViewIntent;
  // A docked Ember turn is running; a browser pin in the URL counts only then.
  emberTurnActive: boolean;
  // A docked Ember test is getting its own browser; run_started fills the run
  // id, and the pane holds this state until it has loaded that run.
  emberTestStart: { workflowRunId: string | null } | null;
  // The turn ended and the backend may still be handing the test's browser to Studio.
  adoptingHandedOffBrowser: boolean;
  // The running browser the docked chat switched to in place of the debug browser. The chat owns it, so reset()
  // (which follows the debug session) leaves it alone.
  emberRunningBrowserSessionId: string | null;
  emberRunningBrowserStream: {
    browserSessionId: string;
    state: StreamState;
  } | null;
  // The pane is named Computer: the agent (or its running run) has a Computer use block.
  showsComputer: boolean;
  setStreamUrl: (url: string | null) => void;
  setDebugStreamState: (
    state: StreamState,
    browserSessionId: string | null,
  ) => void;
  setRunStreamState: (state: StreamState, workflowRunId: string) => void;
  markActivity: () => void;
  clearActivity: () => void;
  reload: () => void;
  setView: (view: BrowserPaneViewIntent) => void;
  setEmberTurnActive: (active: boolean) => void;
  setEmberTestStart: (start: { workflowRunId: string | null } | null) => void;
  setAdoptingHandedOffBrowser: (adopting: boolean) => void;
  setEmberRunningBrowserSessionId: (browserSessionId: string | null) => void;
  setEmberRunningBrowserStreamState: (
    state: StreamState,
    browserSessionId: string,
  ) => void;
  reset: () => void;
};

export const useStudioBrowserStore = create<StudioBrowserState>()((set) => ({
  streamUrl: null,
  debugStream: null,
  runStream: null,
  hasUnseenActivity: false,
  reloadNonce: 0,
  view: "auto",
  emberTurnActive: false,
  emberTestStart: null,
  adoptingHandedOffBrowser: false,
  emberRunningBrowserSessionId: null,
  emberRunningBrowserStream: null,
  showsComputer: false,
  setStreamUrl: (streamUrl) => set({ streamUrl }),
  setDebugStreamState: (state, browserSessionId) =>
    set({ debugStream: { browserSessionId, state } }),
  debugReconnecting: false,
  setDebugReconnecting: (debugReconnecting) => set({ debugReconnecting }),
  setRunStreamState: (state, workflowRunId) =>
    set({ runStream: { workflowRunId, state } }),
  markActivity: () =>
    set((state) =>
      state.hasUnseenActivity ? state : { hasUnseenActivity: true },
    ),
  clearActivity: () =>
    set((state) =>
      state.hasUnseenActivity ? { hasUnseenActivity: false } : state,
    ),
  reload: () => set((state) => ({ reloadNonce: state.reloadNonce + 1 })),
  setView: (view) => set({ view }),
  setEmberTurnActive: (emberTurnActive) =>
    set({ emberTurnActive, emberTestStart: null }),
  setEmberTestStart: (emberTestStart) => set({ emberTestStart }),
  setAdoptingHandedOffBrowser: (adoptingHandedOffBrowser) =>
    set({ adoptingHandedOffBrowser }),
  setEmberRunningBrowserSessionId: (emberRunningBrowserSessionId) =>
    set({ emberRunningBrowserSessionId }),
  setEmberRunningBrowserStreamState: (state, browserSessionId) =>
    set({ emberRunningBrowserStream: { browserSessionId, state } }),
  // Also clears the view intent: workflow navigation resets this store without
  // a selection/run change, so a stale replay pill could otherwise survive.
  reset: () =>
    set({
      streamUrl: null,
      debugStream: null,
      debugReconnecting: false,
      hasUnseenActivity: false,
      view: "auto",
      adoptingHandedOffBrowser: false,
    }),
}));
