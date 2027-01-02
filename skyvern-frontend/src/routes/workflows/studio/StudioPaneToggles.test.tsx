// @vitest-environment jsdom

import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
} from "@testing-library/react";
import {
  BrowserRouter,
  MemoryRouter,
  parsePath,
  useLocation,
} from "react-router-dom";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import { Status } from "@/api/types";
import { TooltipProvider } from "@/components/ui/tooltip";
import { WorkflowPermanentIdContext } from "@/routes/workflows/WorkflowPermanentIdContext";
import { useEmberHeaderStore } from "@/store/useEmberHeaderStore";
import { useStudioBrowserStore } from "@/store/useStudioBrowserStore";

import { useStudioRunSignals } from "./useStudioRunSignals";
import { StudioPaneDefaultsProvider } from "./StudioPaneDefaults";
import { useAgentsWithRunsStore, useStudioPanes } from "./useStudioPanes";
import { StudioPaneToggles } from "./StudioPaneToggles";
import { type StudioPaneId } from "./panes";
import { StudioShellContext } from "./StudioShellContext";
import { claimRunCompletionNotice } from "../workflowRun/runCompletionNotices";

test("completion claims retain the 500 most recently used run IDs", () => {
  const runIds = Array.from(
    { length: 501 },
    (_, index) => `wr_bounded_${index}`,
  );
  const shown: string[] = [];
  const claim = (id: string) =>
    claimRunCompletionNotice(id, () => {
      shown.push(id);
    });
  for (const id of runIds.slice(0, 500)) claim(id);
  expect(claim(runIds[0]!)).toBe(false);
  expect(claim(runIds[500]!)).toBe(true);
  expect(claim(runIds[0]!)).toBe(false);
  expect(claim(runIds[1]!)).toBe(true);
  expect(shown).toEqual([...runIds, runIds[1]]);
});

const { runsQueryMock, runWithWorkflowMock, infiniteRunsMock, copyTextMock } =
  vi.hoisted(() => ({
    runsQueryMock: vi.fn(),
    runWithWorkflowMock: vi.fn(),
    infiniteRunsMock: vi.fn(),
    copyTextMock: vi.fn(),
  }));

vi.mock("@/util/copyText", () => ({
  copyText: (text: string) => copyTextMock(text),
}));

vi.mock("../hooks/useWorkflowRunsQuery", () => ({
  useWorkflowRunsQuery: () => runsQueryMock(),
}));

vi.mock("../hooks/useInfiniteWorkflowRunsQuery", () => ({
  useInfiniteWorkflowRunsQuery: () => infiniteRunsMock(),
}));

function infiniteRuns(runs: Array<Record<string, unknown>>) {
  return {
    data: { pages: [runs] },
    isError: false,
    hasNextPage: false,
    isFetchingNextPage: false,
    fetchNextPage: vi.fn(),
  };
}

vi.mock("../hooks/useWorkflowRunWithWorkflowQuery", () => ({
  useWorkflowRunWithWorkflowQuery: (options: { workflowRunId?: string }) =>
    runWithWorkflowMock(options),
}));

// Radix Popover positioning observes the anchor; jsdom has no ResizeObserver.
if (typeof globalThis.ResizeObserver === "undefined") {
  globalThis.ResizeObserver = class {
    observe() {}
    unobserve() {}
    disconnect() {}
  };
}

const initialBrowserState = useStudioBrowserStore.getState();

function LocationProbe() {
  const location = useLocation();
  const { panes } = useStudioPanes();
  return (
    <>
      <output data-testid="panes">{panes.join(",")}</output>
      <output data-testid="search">{location.search}</output>
      <output data-testid="route-state">
        {JSON.stringify(location.state ?? null)}
      </output>
    </>
  );
}

function ToggleHarness() {
  return (
    <>
      {/* The shell provides these in production (StudioShell root / the
          workflow route resolver). */}
      <WorkflowPermanentIdContext.Provider value="wpid_abc">
        <TooltipProvider delayDuration={0}>
          <StudioPaneToggles />
        </TooltipProvider>
      </WorkflowPermanentIdContext.Provider>
      <LocationProbe />
    </>
  );
}

function renderAt(path = "/workflows/wpid_abc/studio", state?: unknown) {
  return render(
    <MemoryRouter
      initialEntries={[
        state === undefined ? path : { ...parsePath(path), state },
      ]}
    >
      <StudioPaneDefaultsProvider hasBlocks={true}>
        <ToggleHarness />
      </StudioPaneDefaultsProvider>
    </MemoryRouter>,
  );
}

function renderInBrowser(path: string, state: unknown) {
  window.history.replaceState({ usr: state, key: "seed", idx: 0 }, "", path);
  return render(
    <BrowserRouter>
      <StudioPaneDefaultsProvider hasBlocks={true}>
        <ToggleHarness />
      </StudioPaneDefaultsProvider>
    </BrowserRouter>,
  );
}

function tab(name: RegExp | string): HTMLButtonElement {
  return screen.getByRole("button", { name }) as HTMLButtonElement;
}

// The primary run control reads "View Run: <id>" once a run is inspected and
// "Past Runs" otherwise.
function runsTab(): HTMLButtonElement {
  return (
    (screen.queryByRole("button", {
      name: /^View Run/,
    }) as HTMLButtonElement | null) ?? tab(/^Past Runs/)
  );
}

function urlPanes(): string | null {
  const search = screen.getByTestId("search").textContent ?? "";
  return new URLSearchParams(search).get("panes");
}

function currentPanes(): string {
  return screen.getByTestId("panes").textContent ?? "";
}

afterEach(cleanup);
beforeEach(() => {
  localStorage.clear();
  window.history.replaceState(null, "", "/");
  useStudioBrowserStore.setState(initialBrowserState, true);
  useAgentsWithRunsStore.setState({}, true);
  runsQueryMock.mockReturnValue({ data: [] });
  runWithWorkflowMock.mockReturnValue({ data: undefined });
  infiniteRunsMock.mockReturnValue(infiniteRuns([]));
});

describe("StudioPaneToggles structure", () => {
  test("renders the four peer tabs with icon + label", () => {
    runsQueryMock.mockReturnValue({ data: [{ status: Status.Completed }] });
    renderAt();
    for (const label of ["Ember", "Editor", "Browser", "Past Runs"]) {
      expect(tab(new RegExp(`^${label}`))).toBeTruthy();
    }
  });

  test("reflects the built-agent default panes as expanded", () => {
    renderAt();
    expect(tab(/^Editor/).getAttribute("aria-expanded")).toBe("true");
    expect(tab(/^Browser/).getAttribute("aria-expanded")).toBe("false");
    expect(tab(/^Ember/).getAttribute("aria-expanded")).toBe("true");
  });

  test("reflects an explicit ?panes= list", () => {
    renderAt("/workflows/wpid_abc/studio?panes=editor");
    expect(tab(/^Editor/).getAttribute("aria-expanded")).toBe("true");
    expect(tab(/^Ember/).getAttribute("aria-expanded")).toBe("false");
    expect(tab(/^Browser/).getAttribute("aria-expanded")).toBe("false");
  });

  test("the Past Runs control exposes its popover state and target", () => {
    runsQueryMock.mockReturnValue({ data: [{ status: Status.Completed }] });
    renderAt();
    const trigger = tab(/^Past Runs/);

    expect(trigger.getAttribute("aria-expanded")).toBe("false");
    expect(trigger.getAttribute("aria-controls")).toBeTruthy();
  });

  test("explicit ?panes= wins over a run deep link", () => {
    runsQueryMock.mockReturnValue({ data: [{ status: Status.Completed }] });
    renderAt("/workflows/wpid_abc/studio?wr=run_1&panes=ember");
    expect(tab(/^Ember/).getAttribute("aria-expanded")).toBe("true");
    // The inspected-run control reports whether its pane is open.
    expect(runsTab().getAttribute("aria-pressed")).toBe("false");
  });

  test("a block-run deep link opens Browser and the run pane", () => {
    renderAt("/workflows/wpid_abc/studio?wr=run_1&bl=block_1");
    expect(tab(/^Editor/).getAttribute("aria-expanded")).toBe("false");
    expect(tab(/^Browser/).getAttribute("aria-expanded")).toBe("true");
    expect(runsTab().getAttribute("aria-pressed")).toBe("true");
    expect(tab(/^Ember/).getAttribute("aria-expanded")).toBe("false");
  });
});

describe("StudioPaneToggles pane toggling", () => {
  test("opening Ember updates runtime state without creating a panes param", () => {
    renderAt("/workflows/wpid_abc/studio?wr=wr_1");
    fireEvent.click(tab(/^Ember/));
    expect(urlPanes()).toBeNull();
    expect(tab(/^Ember/).getAttribute("aria-expanded")).toBe("true");
  });

  test("closing Ember keeps the committed panes URL unchanged", () => {
    renderAt("/workflows/wpid_abc/studio?panes=editor,ember,browser");
    fireEvent.click(tab(/^Ember/));
    expect(urlPanes()).toBe("editor,ember,browser");
    expect(currentPanes()).toBe("editor,browser");
    expect(tab(/^Ember/).getAttribute("aria-expanded")).toBe("false");
  });

  test("closing the last pane leaves an empty runtime list and preserves the shared URL", () => {
    renderAt("/workflows/wpid_abc/studio?panes=editor");
    fireEvent.click(tab(/^Editor/));
    expect(currentPanes()).toBe("");
    expect(urlPanes()).toBe("editor");
  });

  test("Ember toggling preserves unrelated params without adding panes", () => {
    runsQueryMock.mockReturnValue({ data: [{ status: Status.Completed }] });
    renderAt("/workflows/wpid_abc/studio?wr=run_1&bl=block_1");
    fireEvent.click(tab(/^Ember/));
    const search = screen.getByTestId("search").textContent ?? "";
    const params = new URLSearchParams(search);
    expect(params.get("wr")).toBe("run_1");
    expect(params.get("bl")).toBe("block_1");
    expect(params.get("panes")).toBeNull();
    expect(tab(/^Ember/).getAttribute("aria-expanded")).toBe("true");
  });
});

test("keeps MemoryRouter state when browser history has unrelated state", () => {
  window.history.replaceState(
    { usr: { source: "browser" }, key: "browser", idx: 0 },
    "",
    "/",
  );
  renderAt("/workflows/wpid_abc/studio?panes=editor", { source: "memory" });

  fireEvent.click(tab(/^Browser/));

  expect(currentPanes()).toBe("editor,browser");
  expect(screen.getByTestId("route-state").textContent).toBe(
    '{"source":"memory"}',
  );
});

describe("StudioPaneToggles run tab label", () => {
  test("names the URL's run with its full id in the top bar", () => {
    renderAt("/workflows/wpid_abc/studio?wr=wr_556219201027773764");
    expect(tab("View Run: wr_556219201027773764")).toBeTruthy();
  });

  test("the tab's copy affordance copies the run link without opening the selector", async () => {
    copyTextMock.mockResolvedValue(true);
    renderAt("/workflows/wpid_abc/studio?wr=wr_556219201027773764");

    // CopyButton resets its icon on a 1.5 s timer, which fails the run if it fires after jsdom tears down.
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      fireEvent.click(screen.getByRole("button", { name: "Copy run link" }));

      await waitFor(() =>
        expect(copyTextMock).toHaveBeenCalledWith(
          `${window.location.origin}/runs/wr_556219201027773764`,
        ),
      );
      // The click must not bubble into the popover trigger.
      expect(screen.queryByText("Past runs")).toBeNull();
      await act(() => vi.advanceTimersByTimeAsync(1500));
    } finally {
      vi.useRealTimers();
    }
  });

  test("no copy affordance renders while no run is inspected", () => {
    renderAt();
    expect(screen.queryByRole("button", { name: "Copy run link" })).toBeNull();
  });

  test("keeps Past Runs uninspected when the URL names none", () => {
    runsQueryMock.mockReturnValue({
      data: [{ workflow_run_id: "wr_late", status: Status.Completed }],
    });
    renderAt();
    expect(tab(/^Past Runs/)).toBeTruthy();
    expect(runWithWorkflowMock.mock.lastCall?.[0]).toEqual({
      workflowRunId: undefined,
    });
  });

  test("hides Past Runs while the agent has never run", () => {
    renderAt();
    expect(screen.queryByRole("button", { name: /^Past Runs/ })).toBeNull();
  });
});

describe("StudioPaneToggles run selector", () => {
  test("the Past Runs tab shows, enabled, when the runs check fails", () => {
    runsQueryMock.mockReturnValue({ data: undefined, isError: true });
    renderAt();
    expect(runsTab().disabled).toBe(false);
  });

  test("clicking the Past Runs tab opens the selector without toggling the pane", async () => {
    runsQueryMock.mockReturnValue({ data: [{ status: Status.Completed }] });
    renderAt("/workflows/wpid_abc/studio?panes=ember");
    fireEvent.click(runsTab());
    // The selector popover opens (its "Past runs" header renders)...
    expect(await screen.findByText("Past runs")).toBeTruthy();
    // ...and the run pane is never toggled onto the stage by opening it.
    expect(currentPanes()).toBe("ember");
  });

  test("clicking the current run tab reopens its closed pane directly", () => {
    renderAt("/workflows/wpid_abc/studio?panes=ember&wr=wr_current");

    fireEvent.click(tab("View Run: wr_current"));

    expect(currentPanes()?.split(",")).toContain("overview");
    expect(urlPanes()).toBe("ember");
    expect(screen.queryByText("Past runs")).toBeNull();
  });

  test("clicking the current run tab closes its open pane", () => {
    renderAt("/workflows/wpid_abc/studio?panes=ember,overview&wr=wr_current");

    fireEvent.click(tab("View Run: wr_current"));

    expect(currentPanes()?.split(",")).not.toContain("overview");
  });

  test("at phone width the run control shows an open run pane instead of closing it", () => {
    vi.stubGlobal(
      "matchMedia",
      vi.fn((query: string) => ({
        matches: query === "(max-width: 719px)",
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      })),
    );
    const showPane = vi.fn();
    render(
      <MemoryRouter
        initialEntries={[
          "/workflows/wpid_abc/studio?panes=ember,overview&wr=wr_current",
        ]}
      >
        <StudioPaneDefaultsProvider hasBlocks={true}>
          <StudioShellContext.Provider
            value={{
              emberPortalEl: null,
              setEditorStreamSlot: () => {},
              setBrowserStreamSlot: () => {},
              setRunStreamSlot: () => {},
              showPane,
            }}
          >
            <ToggleHarness />
          </StudioShellContext.Provider>
        </StudioPaneDefaultsProvider>
      </MemoryRouter>,
    );

    try {
      fireEvent.click(tab("View Run: wr_current"));

      expect(currentPanes()?.split(",")).toContain("overview");
      expect(showPane).toHaveBeenCalledWith("overview");
    } finally {
      vi.unstubAllGlobals();
    }
  });

  test("a pane folded for the Doc is shown, not closed, by its toggle", () => {
    const showPane = vi.fn();
    render(
      <MemoryRouter
        initialEntries={["/workflows/wpid_abc/studio?panes=ember,browser"]}
      >
        <StudioPaneDefaultsProvider hasBlocks={true}>
          <StudioShellContext.Provider
            value={{
              emberPortalEl: null,
              setEditorStreamSlot: () => {},
              setBrowserStreamSlot: () => {},
              setRunStreamSlot: () => {},
              showPane,
              isPaneFolded: (id) => id === "browser",
            }}
          >
            <ToggleHarness />
          </StudioShellContext.Provider>
        </StudioPaneDefaultsProvider>
      </MemoryRouter>,
    );

    fireEvent.click(tab(/^Browser/));

    expect(currentPanes()?.split(",")).toContain("browser");
    expect(showPane).toHaveBeenCalledWith("browser");
  });

  const renderFolded = (
    path: string,
    showPane: (id: StudioPaneId) => void,
    folded: StudioPaneId[] = ["browser"],
  ) =>
    render(
      <MemoryRouter initialEntries={[path]}>
        <StudioPaneDefaultsProvider hasBlocks={true}>
          <StudioShellContext.Provider
            value={{
              emberPortalEl: null,
              setEditorStreamSlot: () => {},
              setBrowserStreamSlot: () => {},
              setRunStreamSlot: () => {},
              showPane,
              isPaneFolded: (id) => folded.includes(id),
            }}
          >
            <ToggleHarness />
          </StudioShellContext.Provider>
        </StudioPaneDefaultsProvider>
      </MemoryRouter>,
    );

  test("opening a closed pane from its toggle asks to show it, since it may fold as it opens", () => {
    const showPane = vi.fn();
    // Closed, so not folded yet: only the render after the open can fold it.
    renderFolded("/workflows/wpid_abc/studio?panes=ember", showPane, []);

    fireEvent.click(tab(/^Browser/));

    expect(currentPanes()?.split(",")).toContain("browser");
    expect(showPane).toHaveBeenCalledWith("browser");
  });

  test("a folded Browser's toggle flags new activity", () => {
    useStudioBrowserStore.setState({ hasUnseenActivity: true });
    try {
      renderFolded("/workflows/wpid_abc/studio?panes=ember,browser", vi.fn());
      expect(tab("Browser, new activity")).toBeTruthy();
    } finally {
      useStudioBrowserStore.setState({ hasUnseenActivity: false });
    }
  });

  test("the separate Past runs button opens the selector without toggling the run pane", async () => {
    renderAt("/workflows/wpid_abc/studio?panes=ember&wr=wr_current");

    fireEvent.click(tab("Past Runs"));

    expect(await screen.findByText("Past runs")).toBeTruthy();
    expect(currentPanes()).toBe("ember");
  });

  test("selecting a run opens the run pane and closes the popover", async () => {
    infiniteRunsMock.mockReturnValue(
      infiniteRuns([
        {
          workflow_run_id: "wr_pick",
          status: Status.Completed,
          created_at: "2026-07-20T00:00:00Z",
        },
      ]),
    );
    // A different current run so the picked row is clickable (not the current).
    renderAt("/workflows/wpid_abc/studio?panes=ember&wr=wr_other");
    fireEvent.click(tab("Past Runs"));
    fireEvent.click(await screen.findByText("wr_pick"));

    expect(currentPanes()).toBe("overview,browser");
    expect(urlPanes()).toBeNull();
    expect(screen.getByTestId("search").textContent).toBe("?wr=wr_pick");
    await waitFor(() => expect(screen.queryByText("wr_pick")).toBeNull());
  });

  test("selecting a run asks the shell to show the Run pane (phone view)", async () => {
    infiniteRunsMock.mockReturnValue(
      infiniteRuns([
        {
          workflow_run_id: "wr_pick",
          status: Status.Completed,
          created_at: "2026-07-20T00:00:00Z",
        },
      ]),
    );
    const showPane = vi.fn();
    render(
      <MemoryRouter
        initialEntries={[
          "/workflows/wpid_abc/studio?panes=overview&wr=wr_other",
        ]}
      >
        <StudioPaneDefaultsProvider hasBlocks={true}>
          <StudioShellContext.Provider
            value={{
              emberPortalEl: null,
              setEditorStreamSlot: () => {},
              setBrowserStreamSlot: () => {},
              setRunStreamSlot: () => {},
              showPane,
            }}
          >
            <ToggleHarness />
          </StudioShellContext.Provider>
        </StudioPaneDefaultsProvider>
      </MemoryRouter>,
    );
    fireEvent.click(tab("Past Runs"));
    fireEvent.click(await screen.findByText("wr_pick"));

    expect(showPane).toHaveBeenCalledWith("overview");
  });

  test("does not carry the previous run's route state through a switch-then-open", async () => {
    infiniteRunsMock.mockReturnValue(
      infiniteRuns([
        {
          workflow_run_id: "wr_pick",
          status: Status.Completed,
          created_at: "2026-07-20T00:00:00Z",
        },
      ]),
    );
    renderInBrowser("/workflows/wpid_abc/studio?panes=ember&wr=wr_other", {
      emberMessage: "Fix run A",
    });

    fireEvent.click(tab("Past Runs"));
    fireEvent.click(await screen.findByText("wr_pick"));

    await waitFor(() => {
      const params = new URLSearchParams(
        screen.getByTestId("search").textContent ?? "",
      );
      expect(params.get("wr")).toBe("wr_pick");
      expect(params.has("panes")).toBe(false);
      expect(currentPanes()).toBe("overview,browser");
      expect(screen.getByTestId("route-state").textContent).toBe("null");
    });
    expect(window.history.state.usr).toBeNull();
  });

  test("selecting the already-viewed run reopens the closed run pane", async () => {
    // ?wr=wr_same names the current run but overview is NOT open (pane closed via
    // its ✕). Clicking the current row must still reopen the pane.
    infiniteRunsMock.mockReturnValue(
      infiniteRuns([
        {
          workflow_run_id: "wr_same",
          status: Status.Completed,
          created_at: "2026-07-20T00:00:00Z",
        },
      ]),
    );
    renderAt("/workflows/wpid_abc/studio?panes=ember&wr=wr_same");
    fireEvent.click(tab("Past Runs"));
    fireEvent.click(await screen.findByText("wr_same"));

    expect(currentPanes()?.split(",")).toContain("overview");
    expect(urlPanes()).toBe("ember");
  });
});

describe("StudioPaneToggles run-status dot", () => {
  test("shows a status-colored dot with a status icon for a finalized run", () => {
    runWithWorkflowMock.mockReturnValue({ data: { status: Status.Completed } });
    renderAt("/workflows/wpid_abc/studio?wr=wr_tab");
    const dot = runsTab().querySelector(
      "span.absolute.-right-1",
    ) as HTMLElement | null;
    expect(dot).not.toBeNull();
    expect(dot?.className).toContain("bg-badge-success");
    expect(dot?.querySelector("svg")).not.toBeNull();
  });

  test("uses a different icon per finalized status (not color-only)", () => {
    runWithWorkflowMock.mockReturnValue({
      data: { workflow_run_id: "wr_tab", status: Status.Failed },
    });
    const { unmount } = renderAt("/workflows/wpid_abc/studio?wr=wr_tab");
    const failedIcon = runsTab().querySelector(
      "span.absolute.-right-1 svg",
    )?.outerHTML;
    unmount();
    cleanup();

    runWithWorkflowMock.mockReturnValue({
      data: { workflow_run_id: "wr_tab", status: Status.Canceled },
    });
    renderAt("/workflows/wpid_abc/studio?wr=wr_tab");
    const canceledIcon = runsTab().querySelector(
      "span.absolute.-right-1 svg",
    )?.outerHTML;

    expect(failedIcon).toBeTruthy();
    expect(canceledIcon).toBeTruthy();
    expect(failedIcon).not.toBe(canceledIcon);
  });

  test("includes the finalized run status in the run tab accessible name", () => {
    runWithWorkflowMock.mockReturnValue({
      data: { workflow_run_id: "wr_tab", status: Status.TimedOut },
    });
    renderAt("/workflows/wpid_abc/studio?wr=wr_tab");
    expect(
      screen.getByRole("button", { name: "View Run: wr_tab, timed out" }),
    ).toBeTruthy();
  });

  test("omits the dot while the run is still in flight", () => {
    runWithWorkflowMock.mockReturnValue({ data: { status: Status.Running } });
    renderAt("/workflows/wpid_abc/studio?wr=wr_tab");
    expect(runsTab().querySelector("span.absolute.-right-1")).toBeNull();
  });

  test("tooltips the run status even with labels expanded (no hidden xl:inline gate)", async () => {
    runWithWorkflowMock.mockReturnValue({
      data: { workflow_run_id: "wr_tip", status: Status.Failed },
    });
    renderAt("/workflows/wpid_abc/studio?wr=wr_tab");
    fireEvent.focus(tab(/^View Run: wr_tab/));
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip.textContent).toContain("failed");
  });
});

describe("StudioPaneToggles browser activity", () => {
  test("exposes unseen activity on the Browser tab while its pane is closed", () => {
    useStudioBrowserStore.getState().markActivity();
    renderAt("/workflows/wpid_abc/studio?panes=ember");
    expect(
      screen.getByRole("button", { name: "Browser, new activity" }),
    ).toBeTruthy();
  });

  test("hides the activity dot while the Browser pane is open", () => {
    useStudioBrowserStore.getState().markActivity();
    renderAt("/workflows/wpid_abc/studio?panes=browser");
    expect(
      screen.queryByRole("button", { name: "Browser, new activity" }),
    ).toBeNull();
  });

  test("clears unseen activity when the Browser pane is opened", () => {
    useStudioBrowserStore.getState().markActivity();
    renderAt("/workflows/wpid_abc/studio?panes=ember");
    fireEvent.click(tab(/Browser/));
    expect(useStudioBrowserStore.getState().hasUnseenActivity).toBe(false);
    expect(currentPanes()).toBe("ember,browser");
    expect(urlPanes()).toBe("ember");
  });
});

describe("StudioPaneToggles Ember question", () => {
  afterEach(() => useEmberHeaderStore.getState().setAttention(null));

  test.each(["ember", "browser"])(
    "flags the Ember tab while a question waits (panes=%s)",
    (panes) => {
      useEmberHeaderStore.getState().setAttention("question");
      renderAt(`/workflows/wpid_abc/studio?panes=${panes}`);
      expect(
        screen.getByRole("button", {
          name: "Ember, waiting for your answer",
        }),
      ).toBeTruthy();
    },
  );

  test("names a sign-in request instead of a question", () => {
    useEmberHeaderStore.getState().setAttention("credential");
    renderAt("/workflows/wpid_abc/studio?panes=browser");
    expect(
      screen.getByRole("button", { name: "Ember, needs to sign in" }),
    ).toBeTruthy();
  });

  test("drops the flag once the question is answered", () => {
    useEmberHeaderStore.getState().setAttention("question");
    renderAt("/workflows/wpid_abc/studio?panes=ember");
    act(() => useEmberHeaderStore.getState().setAttention(null));
    expect(
      screen.queryByRole("button", {
        name: "Ember, waiting for your answer",
      }),
    ).toBeNull();
  });
});

describe("StudioPaneToggles keyboard navigation", () => {
  test("the rail is a single tab stop (roving tabindex)", () => {
    renderAt();
    expect(
      ["Ember", "Editor", "Browser"].map(
        (l) => tab(new RegExp(`^${l}`)).tabIndex,
      ),
    ).toEqual([0, -1, -1]);
  });

  // The assertion above only reads three named toggles, so it stayed green
  // while the copy control sat in the rail as a second, permanently-tabbable
  // stop. These count what is actually reachable, in the state that has the
  // most controls.
  test("every control in the rail is reachable by arrow keys, not by Tab", () => {
    renderAt("/workflows/wpid_abc/studio?wr=wr_current");
    const rail = screen.getByRole("navigation", { name: "Studio panes" });
    const tabbable = Array.from(
      rail.querySelectorAll<HTMLElement>("button, a[href], [tabindex]"),
    ).filter((el) => el.tabIndex >= 0);
    expect(tabbable).toHaveLength(1);
  });

  test("the rail nests no interactive control inside another", () => {
    renderAt("/workflows/wpid_abc/studio?wr=wr_current");
    const rail = screen.getByRole("navigation", { name: "Studio panes" });
    expect(
      rail.querySelector("button button, button [tabindex], button [role]"),
    ).toBeNull();
  });

  test("ArrowRight moves across all four tabs and wraps", () => {
    runsQueryMock.mockReturnValue({ data: [{ status: Status.Completed }] });
    renderAt();
    tab(/^Ember/).focus();
    fireEvent.keyDown(tab(/^Ember/), { key: "ArrowRight" });
    expect(document.activeElement).toBe(tab(/^Editor/));
    fireEvent.keyDown(tab(/^Editor/), { key: "ArrowRight" });
    expect(document.activeElement).toBe(tab(/^Browser/));
    fireEvent.keyDown(tab(/^Browser/), { key: "ArrowRight" });
    expect(document.activeElement).toBe(runsTab());
    fireEvent.keyDown(runsTab(), { key: "ArrowRight" });
    expect(document.activeElement).toBe(tab(/^Ember/));
  });

  test("ArrowRight includes the separate Past runs control while inspecting a run", () => {
    renderAt("/workflows/wpid_abc/studio?wr=wr_current");
    fireEvent.focus(tab(/^Browser/));

    fireEvent.keyDown(tab(/^Browser/), { key: "ArrowRight" });
    expect(document.activeElement).toBe(tab("View Run: wr_current"));
    fireEvent.keyDown(tab("View Run: wr_current"), { key: "ArrowRight" });
    expect(document.activeElement).toBe(tab("Copy run link"));
    fireEvent.keyDown(tab("Copy run link"), { key: "ArrowRight" });
    expect(document.activeElement).toBe(tab("Past Runs"));
    fireEvent.keyDown(tab("Past Runs"), { key: "ArrowRight" });
    expect(document.activeElement).toBe(tab(/^Ember/));
  });

  test("ArrowLeft wraps to the last tab and Home returns to the first", () => {
    runsQueryMock.mockReturnValue({ data: [{ status: Status.Completed }] });
    renderAt();
    tab(/^Ember/).focus();
    fireEvent.keyDown(tab(/^Ember/), { key: "ArrowLeft" });
    expect(document.activeElement).toBe(runsTab());
    fireEvent.keyDown(runsTab(), { key: "Home" });
    expect(document.activeElement).toBe(tab(/^Ember/));
  });

  test("arrow keys move focus without toggling panes", () => {
    renderAt();
    fireEvent.keyDown(tab(/^Ember/), { key: "ArrowRight" });
    expect(urlPanes()).toBeNull();
    expect(tab(/^Editor/).getAttribute("aria-expanded")).toBe("true");
  });
});

test("an uninspected latest run never consumes its completion notice", () => {
  const runId = "wr_uninspected";
  const run = { workflow_run_id: runId, status: Status.Running };
  runsQueryMock.mockReturnValue({ data: [run] });
  runWithWorkflowMock.mockReturnValue({ data: run });
  const wrapper = ({ children }: { children: React.ReactNode }) => (
    <MemoryRouter>
      <WorkflowPermanentIdContext.Provider value="wpid_abc">
        {children}
      </WorkflowPermanentIdContext.Provider>
    </MemoryRouter>
  );
  const { result, rerender } = renderHook(useStudioRunSignals, { wrapper });
  expect(result.current.runId).toBeUndefined();
  expect(result.current.runStatus).toBeNull();
  runWithWorkflowMock.mockReturnValue({
    data: { ...run, status: Status.Completed },
  });
  rerender();
  expect(result.current.runStatus).toBeNull();
  expect(runWithWorkflowMock.mock.lastCall?.[0]).toEqual({
    workflowRunId: undefined,
  });
  const displayed: string[] = [];
  expect(
    claimRunCompletionNotice(runId, () => {
      displayed.push("shown on the run's page");
    }),
  ).toBe(true);
  expect(displayed).toEqual(["shown on the run's page"]);
});
