// @vitest-environment jsdom

import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import { useStudioBrowserStore } from "@/store/useStudioBrowserStore";

import { StudioPaneDefaultsProvider } from "./StudioPaneDefaults";
import { useAgentsWithRunsStore, useStudioPanes } from "./useStudioPanes";
import { StudioStageLauncher } from "./StudioStageLauncher";

const { runsQueryMock } = vi.hoisted(() => ({ runsQueryMock: vi.fn() }));

vi.mock("../hooks/useWorkflowRunsQuery", () => ({
  useWorkflowRunsQuery: () => runsQueryMock(),
}));

vi.mock("../hooks/useInfiniteWorkflowRunsQuery", () => ({
  useInfiniteWorkflowRunsQuery: () => ({
    data: { pages: [[]] },
    isError: false,
    hasNextPage: false,
    isFetchingNextPage: false,
    fetchNextPage: vi.fn(),
  }),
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
      <output data-testid="search">{location.search}</output>
      <output data-testid="panes">{panes.join(",")}</output>
    </>
  );
}

function renderAt(path = "/workflows/wpid_1/studio?panes=") {
  return render(
    <TooltipProvider delayDuration={0}>
      <MemoryRouter initialEntries={[path]}>
        <StudioPaneDefaultsProvider hasBlocks={true}>
          <StudioStageLauncher />
          <LocationProbe />
        </StudioPaneDefaultsProvider>
      </MemoryRouter>
    </TooltipProvider>,
  );
}

function currentPanes(): string | null {
  expect(screen.getByTestId("search").textContent).toBe("?panes=");
  return screen.getByTestId("panes").textContent;
}

afterEach(cleanup);
beforeEach(() => {
  useStudioBrowserStore.setState(initialBrowserState, true);
  useAgentsWithRunsStore.setState({}, true);
  runsQueryMock.mockReturnValue({ data: [{ workflow_run_id: "wr_1" }] });
});

describe("StudioStageLauncher", () => {
  test("offers every pane as a labeled button", () => {
    renderAt();
    for (const label of ["Ember", "Editor", "Browser", "Past Runs"]) {
      expect(
        screen.getByRole("button", { name: new RegExp(`^${label}`) }),
      ).toBeTruthy();
    }
  });

  test("leaves out the Past Runs tile while the agent has never run", () => {
    runsQueryMock.mockReturnValue({ data: [] });
    renderAt();
    expect(screen.queryByRole("button", { name: /^Past Runs/ })).toBeNull();
  });

  test("clicking the Past Runs tile opens the selector, not the pane", async () => {
    renderAt();
    fireEvent.click(screen.getByRole("button", { name: /^Past Runs/ }));
    // The selector popover opens; the run pane isn't opened directly.
    expect(await screen.findByText("Past runs")).toBeTruthy();
    expect(currentPanes()).toBe("");
  });

  test("opens the clicked pane", () => {
    renderAt();
    fireEvent.click(screen.getByRole("button", { name: "Editor" }));
    expect(currentPanes()).toBe("editor");
  });

  test("clears unseen browser activity when opening the Browser pane", () => {
    useStudioBrowserStore.getState().markActivity();
    renderAt();
    fireEvent.click(screen.getByRole("button", { name: "Browser" }));
    expect(useStudioBrowserStore.getState().hasUnseenActivity).toBe(false);
    expect(currentPanes()).toBe("browser");
  });
});
