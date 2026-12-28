// @vitest-environment jsdom

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import {
  afterAll,
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  onTestFinished,
  test,
  vi,
} from "vitest";

import { ProxyLocation, Status } from "@/api/types";
import { TooltipProvider } from "@/components/ui/tooltip";
import { useEmberActionStore } from "@/store/useEmberActionStore";
import { useEmberProposalStore } from "@/store/EmberProposalStore";
import {
  clearDeferredEdits,
  deferredEdits,
} from "@/hooks/useDeferredLockedEdit";

const { workflowRunQueryMock, saveWorkflowSpy, getClientMock, realRunQuery } =
  vi.hoisted(() => ({
    workflowRunQueryMock: vi.fn(),
    saveWorkflowSpy: vi.fn(() => Promise.resolve()),
    getClientMock: vi.fn(),
    // The identity cases drive the real query through a seeded cache; the rest
    // only need a payload, so they keep the cheaper stub.
    realRunQuery: { enabled: false },
  }));

vi.mock("../hooks/useWorkflowRunWithWorkflowQuery", async (importOriginal) => {
  const actual =
    await importOriginal<
      typeof import("../hooks/useWorkflowRunWithWorkflowQuery")
    >();
  return {
    useWorkflowRunWithWorkflowQuery: (
      options?: Parameters<typeof actual.useWorkflowRunWithWorkflowQuery>[0],
    ) =>
      realRunQuery.enabled
        ? actual.useWorkflowRunWithWorkflowQuery(options)
        : workflowRunQueryMock(),
  };
});
vi.mock("../editor/hooks/useSaveWorkflow", () => ({
  useSaveWorkflow: () => saveWorkflowSpy,
}));
vi.mock("@/api/AxiosClient", () => ({ getClient: getClientMock }));
const docScreen = vi.hoisted(() => ({
  onScreen: false,
  panes: ["editor"] as string[],
}));
vi.mock("../editor/doc/useDocOnScreen", () => ({
  useDocOnScreen: () => docScreen.onScreen,
}));
vi.mock("./useStudioPanes", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./useStudioPanes")>()),
  useStudioPanes: () => ({ panes: docScreen.panes }),
}));
vi.mock("@/hooks/useCredentialGetter", () => ({
  useCredentialGetter: () => vi.fn(),
}));

import { stringify as toYaml } from "yaml";

import type { BlockYAML } from "@/routes/workflows/types/workflowYamlTypes";
import { snapshotOf } from "@/routes/workflows/editor/workflowChangesSummary";
import {
  SaveRefusedError,
  SaveStaleError,
  useWorkflowHasChangesStore,
  type WorkflowSaveData,
} from "@/store/WorkflowHasChangesStore";
import { useWorkflowSnapshotStore } from "@/store/WorkflowSnapshotStore";
import { useWorkflowTitleStore } from "@/store/WorkflowTitleStore";
import { useWorkflowYamlEditorStore } from "@/store/WorkflowYamlEditorStore";

import { useAutoGenerateWorkflowTitle } from "../hooks/useAutoGenerateWorkflowTitle";
import { taskNodeDefaultData } from "../editor/nodes/TaskNode/types";

import { useRunValidationStore } from "../editor/runValidation/useRunValidationStore";
import {
  DOC_RUN_AGENT_EVENT,
  DOC_SHOW_PROBLEMS_EVENT,
} from "../editor/doc/docKeys";
import { publishDocCriticalProblems } from "../editor/doc/docRunCheckStore";
import { DocEditBar } from "../editor/doc/DocEditing";
import { RunStopButton, SaveButton, TitleSection } from "./StudioTopBar";

// jsdom lacks ResizeObserver, which Radix's tooltip popper constructs once a
// tooltip opens. Install it for this suite only and restore afterward.
class MockResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

beforeAll(() => {
  vi.stubGlobal("ResizeObserver", MockResizeObserver);
});

afterAll(() => {
  vi.unstubAllGlobals();
});

function LocationProbe() {
  const location = useLocation();
  return (
    <>
      <div data-testid="location">
        {location.pathname}
        {location.search}
      </div>
      <div data-testid="location-state">
        {JSON.stringify(location.state ?? null)}
      </div>
    </>
  );
}

function renderAt(
  path: string,
  element = <RunStopButton />,
  queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  }),
) {
  return render(
    <QueryClientProvider client={queryClient}>
      <TooltipProvider delayDuration={0}>
        <MemoryRouter initialEntries={[path]}>
          <Routes>
            <Route
              path="/workflows/:workflowPermanentId/studio"
              element={element}
            />
            <Route
              path="/agents/:workflowPermanentId/run"
              element={<LocationProbe />}
            />
          </Routes>
        </MemoryRouter>
      </TooltipProvider>
    </QueryClientProvider>,
  );
}

function mockRun(status: Status, overrides: Record<string, unknown> = {}) {
  workflowRunQueryMock.mockReturnValue({
    data: {
      workflow_run_id: "wr_1",
      status,
      parameters: { query: "status report", payload: ["alpha"] },
      proxy_location: ProxyLocation.ResidentialDE,
      webhook_callback_url: "https://example.com/webhook",
      max_screenshot_scrolls: 8,
      run_with: "code",
      browser_profile_id: "profile_synthetic",
      task_v2: null,
      workflow: { deleted_at: null },
      ...overrides,
    },
  });
}

// RunStopButton reads this store, so touching it re-renders with the run mock's new value.
function rerenderRun() {
  act(() => useRunValidationStore.setState({ blockingBlocks: [] }));
}

function locationState() {
  return JSON.parse(screen.getByTestId("location-state").textContent ?? "null");
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  realRunQuery.enabled = false;
});
beforeEach(() => mockRun(Status.Running));

describe("RunStopButton concurrency with a live block run", () => {
  test("a running block run keeps both Stop and Run available", () => {
    renderAt("/workflows/wpid_1/studio?wr=wr_1&bl=Block%201");
    expect(screen.queryByRole("button", { name: /Stop/ })).not.toBeNull();
    expect(screen.queryByRole("button", { name: /Run/ })).not.toBeNull();
  });

  test("starting a full run over a live block run asks for a soft confirm", () => {
    renderAt("/workflows/wpid_1/studio?wr=wr_1&bl=Block%201");

    fireEvent.click(screen.getByRole("button", { name: /Run/ }));
    expect(screen.queryByText("Start a full run?")).not.toBeNull();
    expect(screen.queryByTestId("location")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Start full run" }));
    expect(screen.getByTestId("location").textContent).toBe(
      "/agents/wpid_1/run",
    );
    expect(locationState()).toBeNull();
  });

  test("the confirm can be declined without navigating", () => {
    renderAt("/workflows/wpid_1/studio?wr=wr_1&bl=Block%201");

    fireEvent.click(screen.getByRole("button", { name: /Run/ }));
    fireEvent.click(screen.getByRole("button", { name: "Not now" }));

    expect(screen.queryByTestId("location")).toBeNull();
    expect(screen.queryByRole("button", { name: /Stop/ })).not.toBeNull();
  });

  test("a running full run offers Stop only", () => {
    renderAt("/workflows/wpid_1/studio?wr=wr_1");
    expect(screen.queryByRole("button", { name: /Stop/ })).not.toBeNull();
    expect(screen.queryByRole("button", { name: /Run/ })).toBeNull();
  });

  test("an unavailable status replaces Stop with Run for its retained running payload", () => {
    workflowRunQueryMock.mockReturnValue({
      data: {
        workflow_run_id: "wr_1",
        status: Status.Running,
        task_v2: null,
        workflow: { deleted_at: null },
      },
      isError: true,
    });

    renderAt("/workflows/wpid_1/studio?wr=wr_1");
    expect(screen.queryByRole("button", { name: /Stop/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /Run/ })).not.toBeNull();
  });

  test("a run payload retained after the focus clears does not hold Stop open", () => {
    workflowRunQueryMock.mockReturnValue({
      data: {
        workflow_run_id: "wr_1",
        status: Status.Running,
        task_v2: null,
        workflow: { deleted_at: null },
      },
      isError: false,
      isPlaceholderData: true,
    });

    renderAt("/workflows/wpid_1/studio");
    expect(screen.queryByRole("button", { name: /Stop/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /Run/ })).not.toBeNull();
  });

  // An org switch re-keys the query, so the retained payload can carry the
  // focused run's own id while describing the org that was just left.
  test("a placeholder payload does not hold Stop open even when its id matches", () => {
    workflowRunQueryMock.mockReturnValue({
      data: {
        workflow_run_id: "wr_1",
        status: Status.Running,
        task_v2: null,
        workflow: { deleted_at: null },
      },
      isError: false,
      isPlaceholderData: true,
    });

    renderAt("/workflows/wpid_1/studio?wr=wr_1");
    expect(screen.queryByRole("button", { name: /Stop/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /Run/ })).not.toBeNull();
  });

  test("a finalized workflow run reruns with the legacy navigation state", () => {
    mockRun(Status.Completed);
    renderAt("/workflows/wpid_1/studio?wr=wr_1");

    fireEvent.click(screen.getByRole("button", { name: "Re-run" }));

    expect(screen.queryByText("Start a full run?")).toBeNull();
    expect(screen.getByTestId("location").textContent).toBe(
      "/agents/wpid_1/run",
    );
    expect(locationState()).toEqual({
      data: { query: "status report", payload: ["alpha"] },
      proxyLocation: ProxyLocation.ResidentialDE,
      webhookCallbackUrl: "https://example.com/webhook",
      maxScreenshotScrolls: 8,
      runWith: "code",
      browserProfileId: "profile_synthetic",
    });
  });

  test("no focused run starts fresh", () => {
    workflowRunQueryMock.mockReturnValue({ data: undefined });
    renderAt("/workflows/wpid_1/studio");

    fireEvent.click(screen.getByRole("button", { name: "Run" }));

    expect(screen.getByTestId("location").textContent).toBe(
      "/agents/wpid_1/run",
    );
    expect(locationState()).toBeNull();
  });

  test("a finalized block run starts a fresh full run", () => {
    mockRun(Status.Completed);
    renderAt("/workflows/wpid_1/studio?wr=wr_1&bl=Block%201");

    fireEvent.click(screen.getByRole("button", { name: "Run" }));

    expect(screen.getByTestId("location").textContent).toBe(
      "/agents/wpid_1/run",
    );
    expect(locationState()).toBeNull();
  });

  test("a finalized task run starts fresh", () => {
    mockRun(Status.Failed, { task_v2: { task_id: "task_synthetic" } });
    renderAt("/workflows/wpid_1/studio?wr=wr_1");

    fireEvent.click(screen.getByRole("button", { name: "Run" }));

    expect(screen.getByTestId("location").textContent).toBe(
      "/agents/wpid_1/run",
    );
    expect(locationState()).toBeNull();
  });

  test("an editor-open layout is NOT carried into the run form (full runs reset)", () => {
    mockRun(Status.Completed);
    renderAt("/workflows/wpid_1/studio?wr=wr_1&panes=editor,ember");

    fireEvent.click(screen.getByRole("button", { name: "Re-run" }));

    expect(screen.getByTestId("location").textContent).toBe(
      "/agents/wpid_1/run",
    );
  });
});

// Global workflows can't start runs from the studio, but recipe pages run
// them in place — a live run must still be stoppable from the top bar.
describe("RunStopButton stopOnly (global workflows)", () => {
  test("a running run offers Stop and no Run", () => {
    renderAt("/workflows/wpid_1/studio?wr=wr_1", <RunStopButton stopOnly />);
    expect(screen.queryByRole("button", { name: /Stop/ })).not.toBeNull();
    expect(screen.queryByRole("button", { name: /Run/ })).toBeNull();
  });

  test("a running block run offers Stop only — no concurrent full run", () => {
    renderAt(
      "/workflows/wpid_1/studio?wr=wr_1&bl=Block%201",
      <RunStopButton stopOnly />,
    );
    expect(screen.queryByRole("button", { name: /Stop/ })).not.toBeNull();
    expect(screen.queryByRole("button", { name: /Run/ })).toBeNull();
  });

  test("stopping asks for the same soft confirm", () => {
    renderAt("/workflows/wpid_1/studio?wr=wr_1", <RunStopButton stopOnly />);

    fireEvent.click(screen.getByRole("button", { name: /Stop/ }));
    expect(screen.queryByText("Stop this run?")).not.toBeNull();
  });

  test("a finished run renders nothing", () => {
    mockRun(Status.Completed);
    renderAt("/workflows/wpid_1/studio?wr=wr_1", <RunStopButton stopOnly />);
    expect(screen.queryByRole("button")).toBeNull();
  });

  test("no focused run renders nothing", () => {
    workflowRunQueryMock.mockReturnValue({ data: undefined });
    renderAt("/workflows/wpid_1/studio", <RunStopButton stopOnly />);
    expect(screen.queryByRole("button")).toBeNull();
  });
});

const block = (label: string, extra: Record<string, unknown> = {}): BlockYAML =>
  ({ label, block_type: "task", ...extra }) as unknown as BlockYAML;

const saveData = (blocks: Array<BlockYAML>): WorkflowSaveData =>
  ({
    title: "T",
    blocks,
    parameters: [],
    settings: { proxyLocation: "RESIDENTIAL" },
    workflow: {
      title: "T",
      workflow_permanent_id: "wpid_1",
      version: 1,
      workflow_definition: { version: 2, blocks: [], parameters: [] },
    },
  }) as unknown as WorkflowSaveData;

function renderSaveButton(withDoc = false) {
  return render(
    <TooltipProvider delayDuration={0}>
      <SaveButton />
      {withDoc && <DocEditBar />}
    </TooltipProvider>,
  );
}

// The confirmation is gated on live dirtiness computed in the click handler, not
// on the debounced canvas-only `contentDirty` dot — so a YAML edit or an
// edit-then-save inside the debounce window still shows the "Saving Changes"
// list. Each case here has `contentDirty` stale-false to exercise that gap.
describe("SaveButton confirmation gating", () => {
  afterEach(() => {
    useEmberProposalStore.setState({ proposal: null });
    useWorkflowSnapshotStore.getState().clearSnapshot();
    useWorkflowHasChangesStore.setState({
      getSaveData: () => null,
      saveIsPending: false,
      saveBlockedReason: null,
      baseVersions: {},
    });
    useWorkflowYamlEditorStore.setState({
      active: false,
      draft: "",
      entrySnapshot: "",
      authoringInProgress: false,
      emberAcceptance: null,
    });
  });

  test.each([
    {
      lock: { authoringInProgress: true },
      reason: "Finish the current authoring action before saving",
    },
    {
      lock: { emberAcceptance: Symbol("acceptance") },
      reason: "Wait for the Ember change to finish",
    },
  ])(
    "disables Save while the editor is locked: $reason",
    ({ lock, reason }) => {
      const clean = saveData([block("a", { url: "x" })]);
      useWorkflowHasChangesStore.setState({
        getSaveData: () => clean,
        hasChanges: true,
        saveIsPending: false,
      });
      useWorkflowYamlEditorStore.setState(lock);

      renderSaveButton();
      const save = screen.getByRole("button", {
        name: "Save workflow",
        description: reason,
      });
      expect(save.matches(":disabled")).toBe(true);

      act(() =>
        useWorkflowYamlEditorStore.setState({
          authoringInProgress: false,
          emberAcceptance: null,
        }),
      );
      expect(save.matches(":disabled")).toBe(false);
    },
  );

  test("disables Save while the Doc has a pending Ember proposal", () => {
    useEmberProposalStore.setState({ proposal: {} as never });

    renderSaveButton();
    const save = screen.getByRole("button", {
      name: "Save workflow",
      description: "Resolve the Ember proposal before saving.",
    });
    expect(save.matches(":disabled")).toBe(true);

    fireEvent.click(save);
    expect(saveWorkflowSpy).not.toHaveBeenCalled();

    act(() => useEmberProposalStore.setState({ proposal: null }));
    expect(save.matches(":disabled")).toBe(false);
  });

  test("confirms a dirty draft even when contentDirty is stale-false", () => {
    const clean = saveData([block("a", { url: "x" })]);
    const dirty = saveData([block("a", { url: "y" })]);
    useWorkflowHasChangesStore.setState({
      getSaveData: () => dirty,
      saveIsPending: false,
    });
    useWorkflowSnapshotStore.setState({
      snapshot: snapshotOf(clean),
      contentDirty: false,
      userHasEdited: false,
    });

    renderSaveButton();
    fireEvent.click(screen.getByRole("button", { name: "Save workflow" }));

    expect(screen.queryByText("Saving Changes")).not.toBeNull();
    expect(saveWorkflowSpy).not.toHaveBeenCalled();
  });

  test.each([new SaveRefusedError(), new SaveStaleError()])(
    "closes the save dialog after %s",
    async (error) => {
      const clean = saveData([block("a", { url: "x" })]);
      const dirty = saveData([block("a", { url: "y" })]);
      useWorkflowHasChangesStore.setState({
        getSaveData: () => dirty,
        saveIsPending: false,
        hasChanges: true,
      });
      useWorkflowSnapshotStore.setState({
        snapshot: snapshotOf(clean),
        contentDirty: false,
        userHasEdited: false,
      });

      renderSaveButton();
      fireEvent.click(screen.getByRole("button", { name: "Save workflow" }));

      expect(screen.queryByText("Saving Changes")).not.toBeNull();
      saveWorkflowSpy.mockRejectedValueOnce(error);
      fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
      await waitFor(() =>
        expect(screen.queryByText("Saving Changes")).toBeNull(),
      );
      expect(useWorkflowHasChangesStore.getState().hasChanges).toBe(true);
    },
  );

  test.each([
    { name: "existing changes", hasChanges: true, expectedSave: true },
    {
      name: "change check fails with existing changes",
      hasChanges: true,
      checkThrows: true,
      expectedSave: true,
    },
    {
      name: "dirty check fails after a save hint",
      viewerHasSaved: false,
      savedByAnotherPerson: false,
      baseVersion: 1,
      dirtyCheckThrows: true,
    },
    {
      name: "dirty check fails after a confirmation hint",
      viewerHasSaved: false,
      savedByAnotherPerson: true,
      baseVersion: 1,
      dirtyCheckThrows: true,
    },
    {
      name: "no owner marker",
      viewerHasSaved: false,
      savedByAnotherPerson: false,
      baseVersion: 1,
      expectedSave: true,
    },
    {
      name: "other saver",
      viewerHasSaved: false,
      savedByAnotherPerson: true,
      baseVersion: 1,
      expectedConfirm: true,
    },
    {
      name: "other saver from Doc shortcut",
      viewerHasSaved: false,
      savedByAnotherPerson: true,
      baseVersion: 1,
      expectedConfirm: true,
      useShortcut: true,
    },
    {
      name: "other saver from Doc Ctrl+S",
      viewerHasSaved: false,
      savedByAnotherPerson: true,
      baseVersion: 1,
      expectedConfirm: true,
      useShortcut: true,
      useCtrlKey: true,
    },
    {
      name: "Doc shortcut while saving is locked",
      viewerHasSaved: false,
      savedByAnotherPerson: true,
      baseVersion: 1,
      useShortcut: true,
      saveLocked: true,
    },
    {
      name: "stale base with other saver",
      viewerHasSaved: false,
      savedByAnotherPerson: true,
      baseVersion: 2,
    },
    {
      name: "stale base",
      viewerHasSaved: false,
      savedByAnotherPerson: false,
      baseVersion: 2,
    },
    { name: "already saved", viewerHasSaved: true, baseVersion: 1 },
    { name: "null hint", viewerHasSaved: null, baseVersion: 1 },
    { name: "missing hint", baseVersion: 1 },
  ])(
    "Save with $name",
    ({
      hasChanges = false,
      viewerHasSaved,
      savedByAnotherPerson,
      baseVersion,
      checkThrows = false,
      dirtyCheckThrows = false,
      useShortcut = false,
      useCtrlKey = false,
      saveLocked = false,
      expectedSave = false,
      expectedConfirm = false,
    }) => {
      const clean = saveData([block("a", { url: "x" })]);
      clean.workflow.viewer_has_saved = viewerHasSaved;
      clean.workflow.saved_by_another_person = savedByAnotherPerson;
      const snapshot = snapshotOf(clean);
      if (dirtyCheckThrows) {
        Object.defineProperty(clean, "blocks", {
          get: () => {
            throw new Error("dirty check failed");
          },
        });
      }
      let saved = false;
      saveWorkflowSpy.mockImplementationOnce(async () => {
        saved = true;
      });
      useWorkflowHasChangesStore.setState({
        getSaveData: () => {
          if (checkThrows) throw new Error("change check failed");
          return clean;
        },
        saveIsPending: false,
        hasChanges,
        baseVersions: baseVersion === undefined ? {} : { wpid_1: baseVersion },
      });
      useWorkflowSnapshotStore.setState({
        snapshot,
        contentDirty: false,
        userHasEdited: false,
      });
      useWorkflowYamlEditorStore.setState({ authoringInProgress: saveLocked });

      renderSaveButton(useShortcut);
      const requestSave = () => {
        if (useShortcut)
          fireEvent.keyDown(document.body, {
            key: "s",
            metaKey: !useCtrlKey,
            ctrlKey: useCtrlKey,
          });
        else
          fireEvent.click(
            screen.getByRole("button", { name: "Save workflow" }),
          );
      };
      requestSave();

      expect(screen.queryByText("Saving Changes")).toBeNull();
      expect(saved).toBe(expectedSave);
      if (expectedConfirm) {
        expect(screen.getByText("Save without changes?")).toBeTruthy();
        expect(
          screen.getByText(
            "Another person saved this workflow last. If you save it, their scheduled and triggered runs of this workflow will fail at connected-account steps until they save it again. Save only if this workflow should run for you.",
          ),
        ).toBeTruthy();
        fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
        expect(saved).toBe(false);
        requestSave();
        fireEvent.click(screen.getByRole("button", { name: "Save" }));
        expect(saved).toBe(true);
      } else {
        expect(screen.queryByText("Save without changes?")).toBeNull();
      }
      saveWorkflowSpy.mockReset();
    },
  );

  test("confirms an uncommitted YAML-draft edit the canvas hasn't caught up to", () => {
    const canvas = saveData([block("a", { block_type: "code", code: "# a" })]);
    // Baseline and canvas agree; the edit lives only in the YAML draft.
    useWorkflowHasChangesStore.setState({
      getSaveData: () => canvas,
      saveIsPending: false,
    });
    useWorkflowSnapshotStore.setState({
      snapshot: snapshotOf(canvas),
      contentDirty: false,
      userHasEdited: false,
    });
    useWorkflowYamlEditorStore.setState({
      active: true,
      entrySnapshot: toYaml({ parameters: [], blocks: canvas.blocks }),
      draft: toYaml({
        parameters: [],
        blocks: [
          ...canvas.blocks,
          { label: "b", block_type: "code", code: "# b" },
        ],
      }),
    });

    renderSaveButton();
    fireEvent.click(screen.getByRole("button", { name: "Save workflow" }));

    expect(screen.queryByText("Saving Changes")).not.toBeNull();
    expect(saveWorkflowSpy).not.toHaveBeenCalled();
  });

  // A hold used to disable Save outright, which left the reason in a tooltip on a dead control
  // and the only way out (reload) named nowhere the user was looking.
  test("keeps Save live under a hold and explains it in the confirmation instead", () => {
    const clean = saveData([block("a", { url: "x" })]);
    useWorkflowHasChangesStore.setState({
      getSaveData: () => clean,
      saveIsPending: false,
      saveBlockedReason:
        "This workflow changed after Ember staged its proposal.",
    });
    useWorkflowSnapshotStore.setState({
      snapshot: snapshotOf(clean),
      contentDirty: false,
      userHasEdited: false,
    });

    renderSaveButton();
    const save = screen.getByRole("button", {
      name: "Save workflow (paused)",
      description: "This workflow changed after Ember staged its proposal.",
    });
    expect(save.matches(":disabled")).toBe(false);
    fireEvent.click(save);

    expect(
      screen.getByRole("dialog", {
        name: "Save is paused",
        description: "This workflow changed after Ember staged its proposal.",
      }),
    ).toBeTruthy();
    expect(
      screen.queryByRole("button", { name: "Reload and discard my edits" }),
    ).not.toBeNull();
    // The save path refuses while a hold is set, so the dialog offers no save for it to refuse.
    expect(screen.queryByRole("button", { name: "Save changes" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Save anyway" })).toBeNull();
    expect(saveWorkflowSpy).not.toHaveBeenCalled();
  });
});

describe("SaveButton with a new Goal that isn't applied yet", () => {
  const clean = () => saveData([block("a", { url: "x" })]);

  beforeEach(() => {
    const data = clean();
    // A pending Goal change is an unsaved edit.
    useWorkflowHasChangesStore.setState({
      getSaveData: () => data,
      saveIsPending: false,
      hasChanges: true,
    });
    useWorkflowSnapshotStore.setState({
      snapshot: snapshotOf(data),
      contentDirty: false,
      userHasEdited: false,
    });
  });

  afterEach(() => {
    useWorkflowSnapshotStore.getState().clearSnapshot();
    useWorkflowHasChangesStore.setState({
      getSaveData: () => null,
      saveIsPending: false,
    });
    useEmberActionStore.setState({
      pendingGoalChanges: [],
      pendingBuild: null,
      generatingBlockLabel: null,
      queuedBuilds: [],
      undoGoalChange: () => {},
    });
  });

  test("asks instead of saving, and Apply asks the Ember to follow the new Goal", () => {
    useEmberActionStore.setState({
      pendingGoalChanges: [{ label: "a", goal: "New", previousGoal: "Old" }],
    });

    renderSaveButton();
    fireEvent.click(screen.getByRole("button", { name: "Save workflow" }));

    expect(screen.getByText("New Goal not applied")).toBeTruthy();
    expect(saveWorkflowSpy).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Apply new Goal" }));

    expect(useEmberActionStore.getState().pendingBuild).toEqual({
      blockLabel: "a",
      prompt: "New",
      applyingGoalChange: true,
    });
    expect(saveWorkflowSpy).not.toHaveBeenCalled();
  });

  test("Undo and save saves the draft as the undo left it", () => {
    const afterUndo = useWorkflowHasChangesStore.getState().getSaveData;
    const edited = saveData([block("a", { url: "edited" })]);
    useWorkflowHasChangesStore.setState({ getSaveData: () => edited });
    const undoGoalChange = vi.fn(() => {
      useWorkflowHasChangesStore.setState({ getSaveData: afterUndo });
      useEmberActionStore.getState().setPendingGoalChanges([]);
    });
    useEmberActionStore.setState({
      pendingGoalChanges: [{ label: "a", goal: "New", previousGoal: "Old" }],
      undoGoalChange,
    });

    renderSaveButton();
    fireEvent.click(screen.getByRole("button", { name: "Save workflow" }));
    fireEvent.click(
      screen.getByRole("button", { name: "Undo Goal change and save" }),
    );

    expect(undoGoalChange).toHaveBeenCalledWith("a");
    expect(saveWorkflowSpy).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("Saving Changes")).toBeNull();
  });

  test("offers no undo when the old Goal is unknown", () => {
    useEmberActionStore.setState({
      pendingGoalChanges: [{ label: "a", goal: "New", previousGoal: null }],
    });

    renderSaveButton();
    fireEvent.click(screen.getByRole("button", { name: "Save workflow" }));

    expect(screen.getByRole("button", { name: "Apply new Goal" })).toBeTruthy();
    expect(
      screen.queryByRole("button", { name: "Undo Goal change and save" }),
    ).toBeNull();
  });
});

describe("TitleSection title link + edit affordance", () => {
  beforeEach(() => {
    clearDeferredEdits();
    useWorkflowYamlEditorStore.setState({
      commitInProgress: false,
      emberAcceptance: null,
    });
    useWorkflowTitleStore.setState({ title: "My Workflow" });
    useWorkflowHasChangesStore.setState({ hasChanges: false });
  });

  function AutoTitleGenerator() {
    useAutoGenerateWorkflowTitle(
      [
        {
          id: "task-title",
          type: "task",
          position: { x: 0, y: 0 },
          data: {
            ...taskNodeDefaultData,
            label: "task",
            url: "https://example.com",
          },
        },
      ],
      [],
    );
    return null;
  }

  function renderTitleSection(editable = true, generateTitle = false) {
    return render(
      <TooltipProvider delayDuration={0}>
        <MemoryRouter initialEntries={["/agents/wpid_abc/studio"]}>
          <Routes>
            <Route
              path="/agents/:workflowPermanentId/studio"
              element={
                <>
                  {generateTitle && <AutoTitleGenerator />}
                  <TitleSection editable={editable} />
                </>
              }
            />
          </Routes>
        </MemoryRouter>
      </TooltipProvider>,
    );
  }

  test("renders the title as a link to the workflow runs page", () => {
    renderTitleSection();
    const link = screen.getByRole("link", { name: "My Workflow" });
    expect(link.getAttribute("href")).toBe("/agents/wpid_abc/runs");
  });

  test("cues the title as a link and tooltips its runs destination", async () => {
    renderTitleSection();
    const link = screen.getByRole("link", { name: "My Workflow" });
    expect(link.getAttribute("href")).toBe("/agents/wpid_abc/runs");
    // jsdom can't evaluate :hover; pin the color cue.
    expect(link.className).toContain("hover:text-blue-700");
    expect(link.className).toContain("dark:hover:text-blue-400");
    // Radix mounts the tooltip content on focus (visible + a11y copies), so
    // assert the destination label appears rather than a single node.
    fireEvent.focusIn(link);
    expect(
      (await screen.findAllByText("View past runs")).length,
    ).toBeGreaterThan(0);
  });

  test("enters the shared rename input from the edit button and commits into the title + dirty stores", () => {
    renderTitleSection();

    fireEvent.click(
      screen.getByRole("button", { name: "Click to edit title" }),
    );

    const input = screen.getByDisplayValue("My Workflow");
    fireEvent.change(input, { target: { value: "Renamed WF" } });
    fireEvent.blur(input);

    expect(useWorkflowTitleStore.getState().title).toBe("Renamed WF");
    expect(useWorkflowHasChangesStore.getState().hasChanges).toBe(true);
  });

  test.each([
    { commitInProgress: true, emberAcceptance: null },
    { commitInProgress: false, emberAcceptance: Symbol("acceptance") },
  ])("preserves a rename entered before the editor locks: %s", (lock) => {
    renderTitleSection();
    fireEvent.click(
      screen.getByRole("button", { name: "Click to edit title" }),
    );
    const input = screen.getByDisplayValue("My Workflow");
    fireEvent.change(input, { target: { value: "Renamed during save" } });

    act(() => useWorkflowYamlEditorStore.setState(lock));
    fireEvent.blur(input);
    expect(useWorkflowTitleStore.getState().title).toBe("My Workflow");
    expect(useWorkflowHasChangesStore.getState().hasChanges).toBe(false);
    expect(
      (
        screen.getByRole("button", {
          name: "Click to edit title",
        }) as HTMLButtonElement
      ).disabled,
    ).toBe(true);

    act(() =>
      useWorkflowYamlEditorStore.setState({
        commitInProgress: false,
        emberAcceptance: null,
      }),
    );
    expect(useWorkflowTitleStore.getState().title).toBe("Renamed during save");
    expect(useWorkflowHasChangesStore.getState().hasChanges).toBe(true);
  });

  test.each(["My Workflow", "Accepted title"])(
    "resolves a held rename once after remount with store title %s",
    (storeTitle) => {
      const view = renderTitleSection();
      fireEvent.click(
        screen.getByRole("button", { name: "Click to edit title" }),
      );
      fireEvent.change(screen.getByDisplayValue("My Workflow"), {
        target: { value: "Held rename" },
      });
      act(() =>
        useWorkflowYamlEditorStore.setState({
          emberAcceptance: Symbol("queued-send"),
        }),
      );
      view.unmount();
      expect(deferredEdits.get("wpid_abc:title")?.value).toBe("Held rename");
      act(() =>
        useWorkflowTitleStore
          .getState()
          .setTitle(storeTitle, { fromYamlCommit: true }),
      );
      const originalSetTitle = useWorkflowTitleStore.getState().setTitle;
      const setTitle = vi.fn(originalSetTitle);
      useWorkflowTitleStore.setState({ setTitle });
      try {
        renderTitleSection();
        expect(useWorkflowTitleStore.getState().title).toBe(storeTitle);
        expect(useWorkflowHasChangesStore.getState().hasChanges).toBe(false);
        act(() =>
          useWorkflowYamlEditorStore.setState({ emberAcceptance: null }),
        );
        const applies = storeTitle === "My Workflow";
        expect(useWorkflowTitleStore.getState().title).toBe(
          applies ? "Held rename" : storeTitle,
        );
        expect(useWorkflowHasChangesStore.getState().hasChanges).toBe(applies);
        expect(setTitle).toHaveBeenCalledTimes(applies ? 1 : 0);
        expect(deferredEdits.has("wpid_abc:title")).toBe(false);
        act(() =>
          useWorkflowYamlEditorStore.setState({ commitInProgress: true }),
        );
        act(() =>
          useWorkflowYamlEditorStore.setState({ commitInProgress: false }),
        );
        expect(setTitle).toHaveBeenCalledTimes(applies ? 1 : 0);
      } finally {
        useWorkflowTitleStore.setState({ setTitle: originalSetTitle });
      }
    },
  );

  test("keeps a newer store title when the deferred rename conflicts", () => {
    renderTitleSection();
    fireEvent.click(
      screen.getByRole("button", { name: "Click to edit title" }),
    );
    fireEvent.change(screen.getByDisplayValue("My Workflow"), {
      target: { value: "Deferred rename" },
    });
    act(() => useWorkflowYamlEditorStore.setState({ commitInProgress: true }));
    act(() => {
      useWorkflowTitleStore
        .getState()
        .setTitle("Accepted title", { fromYamlCommit: true });
      useWorkflowYamlEditorStore.setState({ commitInProgress: false });
    });
    expect(useWorkflowTitleStore.getState().title).toBe("Accepted title");
    expect(useWorkflowHasChangesStore.getState().hasChanges).toBe(false);
  });

  test.each(["User title", "New Workflow"])(
    "applies pending user rename %s before a pending generated title",
    async (userTitle) => {
      vi.useFakeTimers();
      try {
        useWorkflowTitleStore.setState({
          title: "New Agent",
          titleHasBeenGenerated: false,
        });
        let resolveTitle!: (value: { data: { title: string } }) => void;
        const response = new Promise<{ data: { title: string } }>((resolve) => {
          resolveTitle = resolve;
        });
        const post = vi.fn(() => response);
        getClientMock.mockResolvedValue({ post });
        renderTitleSection(true, true);
        await act(async () => {
          await vi.advanceTimersByTimeAsync(4000);
        });
        expect(post).toHaveBeenCalledTimes(1);
        fireEvent.click(
          screen.getByRole("button", { name: "Click to edit title" }),
        );
        fireEvent.change(screen.getByDisplayValue("New Agent"), {
          target: { value: userTitle },
        });
        act(() =>
          useWorkflowYamlEditorStore.setState({ commitInProgress: true }),
        );
        await act(async () => {
          resolveTitle({ data: { title: "Generated title" } });
        });
        expect(useWorkflowTitleStore.getState().title).toBe("New Agent");
        act(() =>
          useWorkflowYamlEditorStore.setState({ commitInProgress: false }),
        );
        expect(useWorkflowTitleStore.getState().title).toBe(userTitle);
        expect(useWorkflowHasChangesStore.getState().hasChanges).toBe(true);
      } finally {
        vi.useRealTimers();
      }
    },
  );

  test("keeps the runs link but hides the edit button when not editable", () => {
    renderTitleSection(false);
    expect(screen.getByRole("link", { name: "My Workflow" })).toBeTruthy();
    expect(
      screen.queryByRole("button", { name: "Click to edit title" }),
    ).toBeNull();
  });

  test("renders the edit pencil visibly at rest with a borderless hover-bg affordance", () => {
    renderTitleSection();
    const button = screen.getByRole("button", { name: "Click to edit title" });
    // Always visible (no opacity reveal), soft hover background, no border/outline.
    expect(button.className).not.toContain("opacity-0");
    expect(button.className).toContain("hover:bg-slate-500/20");
    expect(button.className).not.toContain("border");
  });
});

// Seeds the payload a run switch leaves behind: the response cached under the key
// of the run now being requested, which is what keepPreviousData hands over.
function seedRetained(
  client: QueryClient,
  requestedId: string,
  runId: string,
  status: Status,
) {
  client.setQueryData(["workflowRun", requestedId], {
    workflow_run_id: runId,
    status,
    parameters: { query: "status report" },
    task_v2: null,
    workflow: { deleted_at: null },
  });
}

function renderRealRunQueryAt(
  path: string,
  seed: (client: QueryClient) => void,
) {
  realRunQuery.enabled = true;
  getClientMock.mockResolvedValue({ get: () => new Promise(() => {}) });
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  seed(client);
  return renderAt(path, <RunStopButton />, client);
}

describe("RunStopButton against a retained run payload", () => {
  test("a run other than the one in view leaves no Stop and no rerun to seed", () => {
    renderRealRunQueryAt("/workflows/wpid_1/studio?wr=wr_1", (client) =>
      seedRetained(client, "wr_1", "wr_previous", Status.Running),
    );

    expect(screen.queryByRole("button", { name: /Stop/ })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Run" }));

    expect(screen.getByTestId("location").textContent).toBe(
      "/agents/wpid_1/run",
    );
    expect(locationState()).toBeNull();
  });

  test("the run actually in view still offers Stop", () => {
    renderRealRunQueryAt("/workflows/wpid_1/studio?wr=wr_1", (client) =>
      seedRetained(client, "wr_1", "wr_1", Status.Running),
    );

    expect(screen.queryByRole("button", { name: /Stop/ })).not.toBeNull();
  });
});

describe("RunStopButton on an agent with no blocks", () => {
  afterEach(() => {
    useWorkflowHasChangesStore.setState({ editorHasBlocks: null });
  });

  test("Run is disabled while the editor has no blocks and enables once one is added", () => {
    workflowRunQueryMock.mockReturnValue({ data: undefined });
    useWorkflowHasChangesStore.setState({ editorHasBlocks: false });
    renderAt("/workflows/wpid_1/studio");

    const runButton = screen.getByRole("button", { name: "Run" });
    expect(runButton.hasAttribute("disabled")).toBe(true);
    fireEvent.click(runButton);
    expect(screen.queryByTestId("location")).toBeNull();

    act(() => {
      useWorkflowHasChangesStore.setState({ editorHasBlocks: true });
    });
    expect(runButton.hasAttribute("disabled")).toBe(false);
    fireEvent.click(runButton);
    expect(screen.getByTestId("location").textContent).toBe(
      "/agents/wpid_1/run",
    );
  });

  test("a live block run does not offer a full run once the editor has no blocks", () => {
    useWorkflowHasChangesStore.setState({ editorHasBlocks: false });
    renderAt("/workflows/wpid_1/studio?wr=wr_1&bl=Block%201");

    const runButton = screen.getByRole("button", { name: /Run/ });
    expect(runButton.hasAttribute("disabled")).toBe(true);
    fireEvent.click(runButton);
    expect(screen.queryByText("Start a full run?")).toBeNull();
    expect(screen.queryByRole("button", { name: /Stop/ })).not.toBeNull();
  });
});

describe("RunStopButton from the Doc", () => {
  afterEach(() => {
    useRunValidationStore.setState({ blockingBlocks: [] });
  });

  test("Shift+Enter on a Doc line opens the run form, as Run does, and does nothing while Run is blocked", () => {
    workflowRunQueryMock.mockReturnValue({ data: undefined });
    useRunValidationStore.setState({
      blockingBlocks: [
        { id: "n1", label: "Log in", ancestorIds: [], path: [] },
      ],
    });
    renderAt("/workflows/wpid_1/studio");
    act(() => {
      window.dispatchEvent(new Event(DOC_RUN_AGENT_EVENT));
    });
    expect(screen.queryByTestId("location")).toBeNull();

    act(() => {
      useRunValidationStore.setState({ blockingBlocks: [] });
    });
    act(() => {
      window.dispatchEvent(new Event(DOC_RUN_AGENT_EVENT));
    });
    expect(screen.getByTestId("location").textContent).toBe(
      "/agents/wpid_1/run",
    );
  });
  test("Shift+Enter during a block run asks the same 'Start a full run?' question as the visible Run", () => {
    renderAt("/workflows/wpid_1/studio?wr=wr_1&bl=Block%201");
    act(() => {
      window.dispatchEvent(new Event(DOC_RUN_AGENT_EVENT));
    });
    expect(screen.queryByText("Start a full run?")).not.toBeNull();
    expect(screen.queryByTestId("location")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Start full run" }));
    expect(screen.getByTestId("location").textContent).toBe(
      "/agents/wpid_1/run",
    );
  });

  test("a block run that ends with the full-run question open does not reopen it with the next block run", () => {
    renderAt("/workflows/wpid_1/studio?wr=wr_1&bl=Block%201");
    act(() => {
      window.dispatchEvent(new Event(DOC_RUN_AGENT_EVENT));
    });
    expect(screen.queryByText("Start a full run?")).not.toBeNull();
    mockRun(Status.Completed);
    rerenderRun();
    mockRun(Status.Running);
    rerenderRun();
    expect(screen.queryByText("Start a full run?")).toBeNull();
  });

  test("Shift+Enter during a full run starts nothing", () => {
    renderAt("/workflows/wpid_1/studio?wr=wr_1");
    act(() => {
      window.dispatchEvent(new Event(DOC_RUN_AGENT_EVENT));
    });
    expect(screen.queryByText("Start a full run?")).toBeNull();
    expect(screen.queryByTestId("location")).toBeNull();
  });
});

describe("RunStopButton with critical Doc problems", () => {
  const critical = [
    {
      key: "n1:fix:0",
      step: "Go to URL · Open the site",
      message: "This step has no URL. Type it on the line, or use @.",
    },
  ];
  beforeEach(() => {
    workflowRunQueryMock.mockReturnValue({ data: undefined });
    docScreen.onScreen = true;
    publishDocCriticalProblems(critical);
  });
  afterEach(() => {
    docScreen.onScreen = false;
    docScreen.panes = ["editor"];
    publishDocCriticalProblems([]);
  });

  test("Escape returns focus to Run, and Fix problems hands the list where focus was", async () => {
    const shown = vi.fn();
    window.addEventListener(DOC_SHOW_PROBLEMS_EVENT, shown);
    try {
      renderAt("/workflows/wpid_1/studio");
      const run = screen.getByRole("button", { name: /Run/ });
      act(() => run.focus());
      fireEvent.click(run);
      fireEvent.keyDown(document.activeElement ?? document.body, {
        key: "Escape",
      });
      expect(screen.queryByText("Run with 1 problem?")).toBeNull();
      await waitFor(() => expect(document.activeElement).toBe(run));

      fireEvent.click(run);
      fireEvent.click(screen.getByRole("button", { name: "Fix problems" }));
      expect(
        (shown.mock.calls[0]![0] as CustomEvent).detail.returnPoint.element,
      ).toBe(run);
    } finally {
      window.removeEventListener(DOC_SHOW_PROBLEMS_EVENT, shown);
    }
  });

  const docLine = (label: string) => {
    const el = document.createElement("div");
    el.setAttribute("data-doc-line", "");
    el.setAttribute("role", "textbox");
    el.setAttribute("aria-label", label);
    el.tabIndex = 0;
    return el;
  };
  // Run pressed from the line at `pressedAt` (inside step n1 unless `topLevel`); the Doc remounts it as
  // `remountedLabel` while the question is open.
  const askFromLine = ({
    labels,
    pressedAt,
    topLevel = false,
  }: {
    labels: string[];
    pressedAt: number;
    topLevel?: boolean;
  }) => {
    renderAt("/workflows/wpid_1/studio");
    const step = document.createElement("div");
    if (!topLevel) step.setAttribute("data-doc-node-id", "n1");
    const lines = labels.map(docLine);
    step.append(...lines);
    document.body.append(step);
    onTestFinished(() => step.remove());
    act(() => lines[pressedAt]!.focus());
    act(() => {
      window.dispatchEvent(new Event(DOC_RUN_AGENT_EVENT));
    });
    expect(screen.queryByText("Run with 1 problem?")).not.toBeNull();
    return lines;
  };
  const remountAndEscape = (line: HTMLElement, remountedLabel: string) => {
    const remounted = docLine(remountedLabel);
    line.replaceWith(remounted);
    fireEvent.keyDown(document.activeElement ?? document.body, {
      key: "Escape",
    });
    return remounted;
  };

  test("Escape returns focus to the remounted line Run was pressed from, not the step's first line", async () => {
    const lines = askFromLine({
      labels: ["navigation navigationGoal", "navigation url"],
      pressedAt: 1,
    });
    const remounted = remountAndEscape(lines[1]!, "navigation url");
    await waitFor(() => expect(document.activeElement).toBe(remounted));
  });

  test("Escape returns to the second of two Notes in a loop when it remounts, not the first", async () => {
    const lines = askFromLine({ labels: ["Note", "Note"], pressedAt: 1 });
    const remounted = remountAndEscape(lines[1]!, "Note");
    await waitFor(() => expect(document.activeElement).toBe(remounted));
    expect(document.activeElement).not.toBe(lines[0]);
  });

  test("Escape falls back to the step's first line when the line Run was pressed from is gone", async () => {
    const lines = askFromLine({
      labels: ["navigation navigationGoal", "navigation url"],
      pressedAt: 1,
    });
    remountAndEscape(lines[1]!, "navigation title");
    await waitFor(() => expect(document.activeElement).toBe(lines[0]));
  });

  test("Escape from a top-level Note that remounted lands on Run, not on the page", async () => {
    const lines = askFromLine({
      labels: ["Note"],
      pressedAt: 0,
      topLevel: true,
    });
    remountAndEscape(lines[0]!, "Note");
    const run = screen.getByRole("button", { name: /Run/ });
    await waitFor(() => expect(document.activeElement).toBe(run));
  });

  test("Fix problems hands the list the pressed line's step, label and index", () => {
    const shown = vi.fn();
    window.addEventListener(DOC_SHOW_PROBLEMS_EVENT, shown);
    onTestFinished(() =>
      window.removeEventListener(DOC_SHOW_PROBLEMS_EVENT, shown),
    );
    const lines = askFromLine({ labels: ["Note", "Note"], pressedAt: 1 });
    fireEvent.click(screen.getByRole("button", { name: "Fix problems" }));
    expect((shown.mock.calls[0]![0] as CustomEvent).detail.returnPoint).toEqual(
      { element: lines[1], stepId: "n1", lineLabel: "Note", lineIndex: 1 },
    );
  });

  test("asked from the 'Start a full run?' question, Escape returns focus to Run", async () => {
    mockRun(Status.Running);
    renderAt("/workflows/wpid_1/studio?wr=wr_1&bl=Block%201");
    const run = screen.getByRole("button", { name: /Run/ });
    fireEvent.click(run);
    const start = screen.getByRole("button", { name: "Start full run" });
    act(() => start.focus());
    fireEvent.click(start);
    expect(screen.queryByText("Run with 1 problem?")).not.toBeNull();
    fireEvent.keyDown(document.activeElement ?? document.body, {
      key: "Escape",
    });
    await waitFor(() => expect(document.activeElement).toBe(run));

    // Fix problems hands the Doc's list the same place to return to, not the closed question's button.
    const shown = vi.fn();
    window.addEventListener(DOC_SHOW_PROBLEMS_EVENT, shown);
    onTestFinished(() =>
      window.removeEventListener(DOC_SHOW_PROBLEMS_EVENT, shown),
    );
    fireEvent.click(run);
    fireEvent.click(screen.getByRole("button", { name: "Start full run" }));
    fireEvent.click(screen.getByRole("button", { name: "Fix problems" }));
    expect(
      (shown.mock.calls[0]![0] as CustomEvent).detail.returnPoint.element,
    ).toBe(run);
  });

  test("the question shows the problems at the click, even if the check changes while it is open", () => {
    renderAt("/workflows/wpid_1/studio");
    fireEvent.click(screen.getByRole("button", { name: /Run/ }));
    act(() => publishDocCriticalProblems([]));
    expect(screen.queryByText("Run with 1 problem?")).not.toBeNull();
    expect(
      screen.queryByText(
        "This step has no URL. Type it on the line, or use @.",
      ),
    ).not.toBeNull();
  });

  test("a question left open when a run starts does not come back after it", () => {
    renderAt("/workflows/wpid_1/studio?wr=wr_1");
    fireEvent.click(screen.getByRole("button", { name: /Run/ }));
    expect(screen.queryByText("Run with 1 problem?")).not.toBeNull();
    mockRun(Status.Running);
    rerenderRun();
    mockRun(Status.Completed);
    rerenderRun();
    expect(screen.queryByText("Run with 1 problem?")).toBeNull();
  });

  test("with the Editor pane closed, Run does not ask", () => {
    docScreen.panes = ["run"];
    renderAt("/workflows/wpid_1/studio");
    fireEvent.click(screen.getByRole("button", { name: /Run/ }));
    expect(screen.queryByText(/Run with/)).toBeNull();
    expect(screen.getByTestId("location").textContent).toBe(
      "/agents/wpid_1/run",
    );
  });

  test("Run asks first and starts nothing; Run anyway opens the run form", () => {
    renderAt("/workflows/wpid_1/studio");
    fireEvent.click(screen.getByRole("button", { name: /Run/ }));
    expect(screen.queryByText("Run with 1 problem?")).not.toBeNull();
    expect(
      screen.queryByText(
        "This step has no URL. Type it on the line, or use @.",
      ),
    ).not.toBeNull();
    expect(screen.queryByTestId("location")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Run anyway" }));
    expect(screen.getByTestId("location").textContent).toBe(
      "/agents/wpid_1/run",
    );
  });

  test("Fix problems opens the Doc's problems list and starts nothing", () => {
    const shown = vi.fn();
    window.addEventListener(DOC_SHOW_PROBLEMS_EVENT, shown);
    try {
      renderAt("/workflows/wpid_1/studio");
      fireEvent.click(screen.getByRole("button", { name: /Run/ }));
      fireEvent.click(screen.getByRole("button", { name: "Fix problems" }));
      expect(shown).toHaveBeenCalled();
      expect(screen.queryByText("Run with 1 problem?")).toBeNull();
      expect(screen.queryByTestId("location")).toBeNull();
    } finally {
      window.removeEventListener(DOC_SHOW_PROBLEMS_EVENT, shown);
    }
  });

  test("Shift+Enter asks the same question", () => {
    renderAt("/workflows/wpid_1/studio");
    act(() => {
      window.dispatchEvent(new Event(DOC_RUN_AGENT_EVENT));
    });
    expect(screen.queryByText("Run with 1 problem?")).not.toBeNull();
    expect(screen.queryByTestId("location")).toBeNull();
  });

  test("with no critical problem, or with the Doc off screen, Run starts at once", () => {
    publishDocCriticalProblems([]);
    renderAt("/workflows/wpid_1/studio");
    fireEvent.click(screen.getByRole("button", { name: /Run/ }));
    expect(screen.queryByText(/Run with/)).toBeNull();
    expect(screen.getByTestId("location").textContent).toBe(
      "/agents/wpid_1/run",
    );
    cleanup();

    // The Visual editor never asks, even while a hidden Doc holds problems.
    publishDocCriticalProblems(critical);
    docScreen.onScreen = false;
    renderAt("/workflows/wpid_1/studio");
    fireEvent.click(screen.getByRole("button", { name: /Run/ }));
    expect(screen.queryByText(/Run with/)).toBeNull();
    expect(screen.getByTestId("location").textContent).toBe(
      "/agents/wpid_1/run",
    );
  });
});
