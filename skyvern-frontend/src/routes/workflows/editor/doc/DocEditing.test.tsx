// @vitest-environment jsdom
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import { useContext, useState } from "react";

import { toast } from "@/components/ui/use-toast";
import { useEmberActionStore } from "@/store/useEmberActionStore";
import { AxiosError } from "axios";

import { useWorkflowHasChangesStore } from "@/store/WorkflowHasChangesStore";
import { useWorkflowHistoryAccessStore } from "@/store/WorkflowHistoryAccessStore";
import {
  useWorkflowYamlEditorStore,
  type YamlCommitOwner,
} from "@/store/WorkflowYamlEditorStore";
import { useWorkflowSnapshotStore } from "@/store/WorkflowSnapshotStore";

import { DocEditableLine, DocEditBar, DocStepPicker } from "./DocEditing";
import { useDocSaveFailureStore } from "./docSaveState";
import { caretOnEdge } from "./docCaret";
import { DocStepHeader } from "./DocStep";
import { WorkflowDocActionsContext } from "./WorkflowDocActionsContext";
import { createDocEditApi, TOP_SCOPE } from "./docEditApi";
import { clearDocAnnouncement, docAnnouncement } from "./docAnnounce";
import type { DocGraph } from "./docGraphEdits";
import { getElements } from "../workflowEditorUtils";
import { isWorkflowBlockNode } from "../nodes";
import { block, code, forLoop, settings } from "./docTestBlocks";
import { docStepProblems } from "./docProblems";

const save = vi.hoisted(() => vi.fn(async () => undefined));
const catalogState = vi.hoisted(() => ({
  data: undefined as
    | Array<{ id: string; status: "live" | "comingSoon" }>
    | undefined,
}));
vi.mock("@/components/ui/use-toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/components/ui/use-toast")>()),
  toast: vi.fn(),
}));
vi.mock("../hooks/useSaveWorkflow", () => ({ useSaveWorkflow: () => save }));
vi.mock("./useDocLatestRunCompleted", () => ({
  useDocLatestRunCompleted: () => false,
}));
vi.mock("@/hooks/useIntegrationCatalogQuery", () => ({
  useIntegrationCatalogQuery: () => ({ data: catalogState.data }),
}));

afterEach(() => {
  cleanup();
  save.mockClear();
  catalogState.data = undefined;
  useEmberActionStore.setState({ pendingGoalChanges: [] });
  useWorkflowHistoryAccessStore.getState().reset();
  useWorkflowSnapshotStore.getState().clearSnapshot();
  useWorkflowHasChangesStore.setState({
    hasChanges: false,
    baseVersions: {},
    getSaveData: () => null,
  });
  useWorkflowYamlEditorStore.setState({ editorOwner: null, pendingSaves: {} });
  useDocSaveFailureStore.setState({ failures: {} });
});

describe("Doc edit bar row", () => {
  test("an idle bar reserves its phone row only when it floats", () => {
    const { container, rerender } = render(<DocEditBar floating />);
    expect(container.querySelector('[aria-hidden="true"]')).toBeTruthy();
    rerender(<DocEditBar />);
    expect(container.querySelector('[aria-hidden="true"]')).toBe(null);
  });
});

describe("Doc Save", () => {
  test("asks about a new Goal that isn't applied before saving", () => {
    useWorkflowHasChangesStore.setState({ hasChanges: true });
    useEmberActionStore.setState({
      pendingGoalChanges: [
        { label: "read_total", goal: "Read the total", previousGoal: "Old" },
      ],
    });
    render(<DocEditBar />);

    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(screen.getByText("New Goal not applied")).toBeTruthy();
    expect(save).not.toHaveBeenCalled();
  });

  test("saves straight away when no Goal is pending", () => {
    useWorkflowHasChangesStore.setState({ hasChanges: true });
    render(<DocEditBar />);

    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(save).toHaveBeenCalledTimes(1);
  });

  test.each([
    { name: "existing changes", hasChanges: true, expectedSave: true },
    {
      name: "changes after another saver",
      hasChanges: true,
      viewerHasSaved: false,
      savedByAnotherPerson: true,
      baseVersion: 1,
      expectedSave: true,
    },
    {
      name: "other saver",
      viewerHasSaved: false,
      savedByAnotherPerson: true,
      baseVersion: 1,
    },
    {
      name: "no owner marker",
      viewerHasSaved: false,
      savedByAnotherPerson: false,
      baseVersion: 1,
      expectedSave: true,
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
    "Cmd+S with $name",
    ({
      hasChanges = false,
      viewerHasSaved,
      savedByAnotherPerson,
      baseVersion,
      expectedSave = false,
    }) => {
      let saved = false;
      save.mockImplementationOnce(async () => {
        saved = true;
      });
      useWorkflowHasChangesStore.setState({
        hasChanges,
        baseVersions: baseVersion === undefined ? {} : { wpid_1: baseVersion },
        getSaveData: () =>
          ({
            workflow: {
              workflow_permanent_id: "wpid_1",
              version: 1,
              viewer_has_saved: viewerHasSaved,
              saved_by_another_person: savedByAnotherPerson,
            },
          }) as never,
      });
      render(<DocEditBar />);

      const proceeded = fireEvent.keyDown(document.body, {
        key: "s",
        metaKey: true,
      });

      expect(proceeded).toBe(false);
      expect(saved).toBe(expectedSave);
      save.mockReset();
    },
  );

  test("a failed save says why, keeps the edit and offers Try again", async () => {
    useWorkflowYamlEditorStore.setState({
      editorOwner: { workflowPermanentId: "wpid_1", active: true },
    });
    useWorkflowHasChangesStore.setState({ hasChanges: true });
    save.mockRejectedValueOnce(new AxiosError("Network Error", "ERR_NETWORK"));
    render(<DocEditBar />);

    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(
      await screen.findByText(/Couldn't save: can't reach the server/),
    ).toBeTruthy();
    expect(screen.queryByText("Unsaved changes")).toBe(null);
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(save).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.queryByText(/Couldn't save/)).toBe(null));
  });

  test("a failed save releases its own workflow's lock, not the one now open", async () => {
    const a: YamlCommitOwner = { workflowPermanentId: "wpid_a", active: true };
    const b: YamlCommitOwner = { workflowPermanentId: "wpid_b", active: true };
    const pending = (owner: YamlCommitOwner) => ({
      owner,
      kind: "save" as const,
      persisting: true,
    });
    useWorkflowYamlEditorStore.setState({
      editorOwner: a,
      pendingSaves: { wpid_a: pending(a), wpid_b: pending(b) },
    });
    useWorkflowHasChangesStore.setState({ hasChanges: true });
    save.mockImplementationOnce(async () => {
      useWorkflowYamlEditorStore.setState({ editorOwner: b });
      throw new AxiosError("Network Error", "ERR_NETWORK");
    });
    render(<DocEditBar />);

    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() =>
      expect(
        useWorkflowYamlEditorStore.getState().pendingSaves.wpid_a,
      ).toBeUndefined(),
    );
    expect(
      useWorkflowYamlEditorStore.getState().pendingSaves.wpid_b?.persisting,
    ).toBe(true);
    // The reason belongs to the workflow that failed, not to the one now open.
    expect(useDocSaveFailureStore.getState().failures).toEqual({
      wpid_a: "can't reach the server",
    });
    expect(screen.queryByText(/Couldn't save/)).toBe(null);
  });

  test("a failure recorded for another workflow does not show on this bar", () => {
    useWorkflowYamlEditorStore.setState({
      editorOwner: { workflowPermanentId: "wpid_b", active: true },
    });
    useDocSaveFailureStore.setState({
      failures: { wpid_a: "can't reach the server" },
    });
    useWorkflowHasChangesStore.setState({ hasChanges: true });
    render(<DocEditBar />);

    expect(screen.queryByText(/Couldn't save/)).toBe(null);
    expect(screen.getByRole("button", { name: "Save" })).toBeTruthy();
  });

  test("the bar drops only its own workflow's failure when the Doc unmounts or has no unsaved changes", () => {
    useWorkflowYamlEditorStore.setState({
      editorOwner: { workflowPermanentId: "wpid_1", active: true },
    });
    const failures = {
      wpid_1: "can't reach the server",
      wpid_2: "the server had a problem",
    };
    useDocSaveFailureStore.setState({ failures });
    useWorkflowHasChangesStore.setState({ hasChanges: true });
    const { unmount } = render(<DocEditBar />);
    expect(
      screen.getByText(/Couldn't save: can't reach the server/),
    ).toBeTruthy();
    unmount();
    expect(useDocSaveFailureStore.getState().failures).toEqual({
      wpid_2: "the server had a problem",
    });

    useDocSaveFailureStore.setState({ failures });
    render(<DocEditBar />);
    act(() => useWorkflowHasChangesStore.getState().setHasChanges(false));
    expect(useDocSaveFailureStore.getState().failures).toEqual({
      wpid_2: "the server had a problem",
    });
  });

  test("says Saved, not Unsaved, once the doc is back at the saved version", async () => {
    useWorkflowHasChangesStore.setState({ hasChanges: true });
    useWorkflowSnapshotStore.setState({
      snapshot: {} as never,
      userHasEdited: true,
      contentDirty: false,
    });
    useWorkflowHistoryAccessStore.setState({ canRedo: true });
    render(<DocEditBar floating />);

    await waitFor(() => expect(screen.getByText("Saved")).toBeTruthy());
    expect(useWorkflowHasChangesStore.getState().hasChanges).toBe(false);
    expect(screen.queryByText("Unsaved changes")).toBe(null);
  });
});

describe("Add a step search", () => {
  beforeEach(() => {
    globalThis.ResizeObserver ??= class {
      observe() {}
      unobserve() {}
      disconnect() {}
    } as unknown as typeof ResizeObserver;
    Element.prototype.scrollIntoView ??= () => {};
  });

  test("Turn into applies the new type and closes the action menu and picker", async () => {
    const graph = getElements(
      [
        block("text_prompt", "draft", null, {
          prompt: "Draft a summary",
          parameters: [],
        }),
      ],
      settings(),
      true,
    ) as DocGraph;
    const node = graph.nodes.find(isWorkflowBlockNode)!;
    let applied = graph;
    const edit = createDocEditApi({
      ...graph,
      edits: {
        apply: (next) => {
          applied = next;
        },
        update: () => {},
        addStep: () => null,
        duplicate: () => {},
      },
      finallyId: null,
      workflowId: "wpid_test",
      selectBranch: () => {},
      selectedBranch: () => undefined,
      inputKeys: [],
      credentialKeys: new Set(),
    });
    function Header() {
      const actions = useContext(WorkflowDocActionsContext);
      return (
        <WorkflowDocActionsContext.Provider
          value={{ ...actions, editable: true, edit }}
        >
          <DocStepHeader
            node={node}
            editable
            showRunControl={false}
            place={{ scope: TOP_SCOPE, index: 0, count: 1, isFinally: false }}
          />
        </WorkflowDocActionsContext.Provider>
      );
    }
    render(<Header />);
    const tag = screen.getByRole("button", { name: /step draft, actions/ });
    fireEvent.click(tag);
    const mainMenu = screen.getByRole("menu");
    fireEvent.keyDown(screen.getByRole("menuitem", { name: "Turn into…" }), {
      key: "ArrowRight",
    });
    const wait = await screen.findByRole("option", { name: /^Wait/ });
    expect(mainMenu.contains(wait)).toBe(false);
    fireEvent.click(wait);

    await waitFor(() =>
      expect(
        applied.nodes.find((candidate) => candidate.id === node.id)?.type,
      ).toBe("wait"),
    );
    expect(tag.getAttribute("aria-expanded")).toBe("false");
    expect(screen.queryByPlaceholderText("Turn into…")).toBeNull();
    expect(docAnnouncement()).toBe("Turned into Wait");
  });

  describe("grip menu announcements", () => {
    function setup() {
      clearDocAnnouncement();
      const graph = getElements(
        [
          block("text_prompt", "first", null, { prompt: "A", parameters: [] }),
          block("text_prompt", "second", null, { prompt: "B", parameters: [] }),
        ],
        settings(),
        true,
      ) as DocGraph;
      const node = graph.nodes.filter(isWorkflowBlockNode)[1]!;
      const edit = createDocEditApi({
        ...graph,
        edits: {
          apply: () => {},
          update: () => {},
          addStep: () => null,
          duplicate: () => {},
        },
        finallyId: null,
        workflowId: "wpid_test",
        selectBranch: () => {},
        selectedBranch: () => undefined,
        inputKeys: [],
        credentialKeys: new Set(),
      });
      function Header() {
        const actions = useContext(WorkflowDocActionsContext);
        return (
          <WorkflowDocActionsContext.Provider
            value={{
              ...actions,
              editable: true,
              edit,
              outputUsers: () => [],
              destinations: () => [
                {
                  label: "Top of the doc",
                  scope: TOP_SCOPE,
                  index: 0,
                  insideOf: null,
                },
              ],
            }}
          >
            <DocStepHeader
              node={node}
              editable
              showRunControl={false}
              place={{ scope: TOP_SCOPE, index: 1, count: 2, isFinally: false }}
            />
          </WorkflowDocActionsContext.Provider>
        );
      }
      render(<Header />);
      fireEvent.click(
        screen.getByRole("button", { name: /step second, actions/ }),
      );
    }

    test("Move up says so", async () => {
      setup();
      fireEvent.click(screen.getByRole("menuitem", { name: "Move up" }));
      expect(docAnnouncement()).toBe("Moved up");
    });

    test("Move to… names the place", async () => {
      setup();
      fireEvent.click(screen.getByRole("menuitem", { name: "Move to…" }));
      fireEvent.click(await screen.findByText("Top of the doc"));
      await waitFor(() =>
        expect(docAnnouncement()).toBe("Moved to Top of the doc"),
      );
    });

    test("Duplicate and Delete name the step", async () => {
      setup();
      fireEvent.click(screen.getByRole("menuitem", { name: "Duplicate" }));
      await waitFor(() => expect(docAnnouncement()).toBe("Duplicated second"));
      fireEvent.click(
        screen.getByRole("button", { name: /step second, actions/ }),
      );
      fireEvent.click(screen.getByRole("menuitem", { name: "Delete" }));
      // Delete keeps its toast, which announces itself; the announcer stays silent so it is not read twice.
      await waitFor(() =>
        expect(toast).toHaveBeenCalledWith(
          expect.objectContaining({ title: "Deleted second" }),
        ),
      );
      expect(docAnnouncement()).not.toMatch(/Deleted/);
    });
  });

  test("Power BI is offered only when the served catalog marks it live", () => {
    const { rerender } = render(<DocStepPicker onPick={() => {}} />);
    expect(screen.queryByRole("option", { name: /Power BI Query/ })).toBeNull();
    catalogState.data = [{ id: "powerbi", status: "comingSoon" }];
    rerender(<DocStepPicker onPick={() => {}} />);
    expect(screen.queryByRole("option", { name: /Power BI Query/ })).toBeNull();
    catalogState.data = [{ id: "powerbi", status: "live" }];
    rerender(<DocStepPicker onPick={() => {}} />);
    expect(screen.getByRole("option", { name: /Power BI Query/ })).toBeTruthy();
  });

  test.each([false, true])(
    "an exact step name comes first, above steps that only mention it (Demonstrate offered: %s)",
    (withDemonstrate) => {
      render(
        <DocStepPicker
          onPick={() => {}}
          onDemonstrate={withDemonstrate ? () => {} : undefined}
        />,
      );
      fireEvent.change(screen.getByPlaceholderText("Add a step…"), {
        target: { value: "Wait" },
      });
      const options = screen.getAllByRole("option");
      expect(options[0]!.textContent).toMatch(/^Wait/);
      expect(options[0]!.getAttribute("aria-selected")).toBe("true");
    },
  );

  function enterPick(query: string, withDemonstrate: boolean) {
    let picked = "nothing";
    render(
      <DocStepPicker
        onPick={(type) => {
          picked = type;
        }}
        onDemonstrate={
          withDemonstrate
            ? () => {
                picked = "demonstrate";
              }
            : undefined
        }
      />,
    );
    const input = screen.getByPlaceholderText("Add a step…");
    fireEvent.change(input, { target: { value: query } });
    fireEvent.keyDown(input, { key: "Enter" });
    cleanup();
    return picked;
  }

  test.each([
    "co",
    "te",
    "task",
    "ac",
    "em",
    "re",
    "wait",
    "if",
    "for",
    "email",
    "browser",
    "loop",
    "text",
  ])(
    "Enter after %j picks the same step whether Demonstrate is offered or not",
    (query) => {
      const without = enterPick(query, false);
      expect(without).not.toBe("nothing");
      expect(enterPick(query, true)).toBe(without);
    },
  );

  test.each(["co", "re"])(
    "a %j query leaves Demonstrate task out of the list",
    (query) => {
      render(<DocStepPicker onPick={() => {}} onDemonstrate={() => {}} />);
      fireEvent.change(screen.getByPlaceholderText("Add a step…"), {
        target: { value: query },
      });
      expect(
        screen.queryByRole("option", { name: /Demonstrate task/ }),
      ).toBeNull();
    },
  );

  test("Demonstrate task is the first item while nothing is typed", () => {
    render(<DocStepPicker onPick={() => {}} onDemonstrate={() => {}} />);
    const options = screen.getAllByRole("option");
    expect(options[0]!.textContent).toMatch(/^Demonstrate task/);
    expect(options[0]!.getAttribute("aria-selected")).toBe("true");
  });

  test.each(["demonstrate", "demo"])(
    "Enter after %j starts a demonstration",
    (query) => {
      expect(enterPick(query, true)).toBe("demonstrate");
    },
  );

  test("a query that matches a step and Demonstrate lists Demonstrate after the step", () => {
    render(<DocStepPicker onPick={() => {}} onDemonstrate={() => {}} />);
    fireEvent.change(screen.getByPlaceholderText("Add a step…"), {
      target: { value: "task" },
    });
    const names = screen.getAllByRole("option").map((o) => o.textContent);
    const demonstrate = names.findIndex((n) =>
      n?.startsWith("Demonstrate task"),
    );
    expect(demonstrate).toBeGreaterThan(0);
  });

  test("the words the Doc shows put Conditional and Loop first, even when another group mentions them", () => {
    render(<DocStepPicker onPick={() => {}} />);
    const input = screen.getByPlaceholderText("Add a step…");
    fireEvent.change(input, { target: { value: "If" } });
    expect(screen.getAllByRole("option")[0]!.textContent).toMatch(
      /^Conditional/,
    );
    fireEvent.change(input, { target: { value: "For" } });
    expect(screen.getAllByRole("option")[0]!.textContent).toMatch(/^Loop/);
  });
});

describe("caretOnEdge", () => {
  test("a caret with no box in the middle of wrapped text is not on an edge", () => {
    const rect = (top: number, height: number) =>
      ({ top, bottom: top + height, height }) as DOMRect;
    const el = document.createElement("div");
    el.contentEditable = "true";
    el.textContent = "first wrapped line second wrapped line";
    el.getBoundingClientRect = () => rect(0, 40);
    document.body.appendChild(el);
    const proto = Range.prototype as unknown as Record<string, unknown>;
    const saved = [proto.getClientRects, proto.getBoundingClientRect];
    // jsdom has no layout: a collapsed caret has no box, and the one character next to it sits on the second line.
    proto.getBoundingClientRect = () => rect(0, 0);
    proto.getClientRects = function (this: Range) {
      return this.startOffset === 25 && this.endOffset === 26
        ? [rect(20, 20)]
        : [];
    };
    try {
      const text = el.firstChild as Text;
      const range = document.createRange();
      range.setStart(text, 25);
      range.collapse(true);
      window.getSelection()!.removeAllRanges();
      window.getSelection()!.addRange(range);
      expect(caretOnEdge(el, "first")).toBe(false);
      expect(caretOnEdge(el, "last")).toBe(true);
    } finally {
      [proto.getClientRects, proto.getBoundingClientRect] = saved;
      el.remove();
    }
  });
});

describe("@ in a loop's list", () => {
  beforeEach(() => {
    globalThis.ResizeObserver ??= class {
      observe() {}
      unobserve() {}
      disconnect() {}
    } as unknown as typeof ResizeObserver;
    Element.prototype.scrollIntoView ??= () => {};
  });
  afterEach(() => {
    Reflect.deleteProperty(document, "execCommand");
  });

  test("Enter on the array field fills the slot with its list, not a new input, and the loop can run", () => {
    let current = getElements(
      [
        block("extraction", "extraction_1", "books", {
          data_extraction_goal: "List the titles",
          data_schema: {
            type: "object",
            properties: { titles: { type: "array" } },
          },
        }),
        forLoop("books", null, [code("inner", null)], {
          loop_over: null,
          loop_variable_reference: null,
        }),
      ],
      settings(),
      true,
    ) as DocGraph;
    const edit = createDocEditApi({
      ...current,
      edits: {
        apply: (next) => {
          current = next;
        },
        update: (change) => {
          current = { ...current, nodes: change(current.nodes) };
        },
        addStep: () => null,
        duplicate: () => {},
      },
      finallyId: null,
      workflowId: "wpid_test",
      selectBranch: () => {},
      selectedBranch: () => undefined,
      inputKeys: [],
      credentialKeys: new Set(),
    });
    const loopId = current.nodes.find((n) => n.type === "loop")!.id;
    const created: string[] = [];
    function Line() {
      const actions = useContext(WorkflowDocActionsContext);
      return (
        <WorkflowDocActionsContext.Provider
          value={{
            ...actions,
            createInput: (key) => {
              created.push(key);
              return true;
            },
          }}
        >
          <DocEditableLine
            value=""
            editable
            autoFocus
            label="books description"
            references={() => edit.references(loopId, false)}
            onChange={(v) => edit.setText(loopId, "description", v)}
          />
        </WorkflowDocActionsContext.Provider>
      );
    }
    render(<Line />);
    const line = screen.getByRole("textbox", { name: "books description" });
    // jsdom has neither execCommand nor innerText: type the text the way the browser would.
    Object.assign(document, {
      execCommand: (_command: string, _ui: boolean, text: string) => {
        Object.defineProperty(line, "innerText", {
          value: text,
          configurable: true,
        });
        fireEvent.input(line);
        return true;
      },
    });
    fireEvent.keyDown(line, { key: "@" });
    expect(
      screen.getByRole("option", {
        name: "titlesList in extraction_1_output",
      }),
    ).toBeTruthy();
    const search = screen.getByPlaceholderText("Insert a reference…");
    fireEvent.change(search, { target: { value: "titles" } });
    fireEvent.keyDown(search, { key: "Enter" });

    expect(screen.queryByRole("option")).toBeNull();
    expect(created).toEqual([]);
    const loop = current.nodes.find((n) => n.id === loopId)!;
    expect(loop.data).toMatchObject({
      loopVariableReference:
        "{{ extraction_1_output.extracted_information.titles }}",
    });
    expect(docStepProblems(current.nodes).has(loopId)).toBe(false);
  });
});

describe("a step's long text while it is edited", () => {
  // The view and the read-only span measure by their text; the editing span measures `editingLines` lines.
  let viewLines = 5;
  let editingLines = 5;
  beforeEach(() => {
    Object.defineProperty(HTMLSpanElement.prototype, "scrollHeight", {
      configurable: true,
      get(this: HTMLSpanElement) {
        return (
          (this.getAttribute("contenteditable") ? editingLines : viewLines) *
          24.8
        );
      },
    });
  });
  afterEach(() => {
    // @ts-expect-error removing the jsdom layout stub restores the prototype's own getter
    delete HTMLSpanElement.prototype.scrollHeight;
  });
  function Line({
    autoFocus = false,
    editable = true,
    stayFolded = false,
  }: {
    autoFocus?: boolean;
    editable?: boolean;
    stayFolded?: boolean;
  }) {
    const [open, setOpen] = useState(false);
    const [value, setValue] = useState("");
    return (
      <DocEditableLine
        value={value}
        editable={editable}
        autoFocus={autoFocus}
        multiline
        label="new_step navigationGoal"
        collapse={{
          open,
          setOpen: stayFolded ? () => {} : setOpen,
          name: "new_step",
        }}
        onChange={setValue}
      />
    );
  }
  const line = () =>
    screen.getByRole("textbox", { name: "new_step navigationGoal" });

  test("a line that starts in editing opens its text, so typing past three lines never folds it, editing or after", () => {
    viewLines = editingLines = 5;
    render(<Line autoFocus />);
    expect(line().getAttribute("contenteditable")).toBe("plaintext-only");
    expect(line().style.overflow).toBe("");
    fireEvent.blur(line());
    expect(line().getAttribute("contenteditable")).toBeNull();
    expect(line().style.overflow).toBe("");
    expect(
      screen
        .getByRole("button", { name: /^Show less/ })
        .getAttribute("aria-expanded"),
    ).toBe("true");
  });

  test("the editing line is never clamped, even while its text is folded", () => {
    viewLines = editingLines = 5;
    render(<Line stayFolded />);
    expect(line().style.overflow).toBe("hidden");
    fireEvent.focus(line());
    expect(line().getAttribute("contenteditable")).toBe("plaintext-only");
    expect(line().style.overflow).toBe("");
    expect(screen.getByRole("button", { name: /^Show more/ })).toBeTruthy();
  });

  test("only the view decides the control: a view that fits shows none while editing, one that overflows keeps it", () => {
    viewLines = 2;
    editingLines = 4;
    render(<Line />);
    fireEvent.focus(line());
    expect(line().getAttribute("contenteditable")).toBe("plaintext-only");
    expect(screen.queryByRole("button", { name: /^Show/ })).toBeNull();
    fireEvent.blur(line());
    expect(screen.queryByRole("button", { name: /^Show/ })).toBeNull();
    cleanup();

    viewLines = 5;
    editingLines = 2;
    render(<Line />);
    fireEvent.focus(line());
    expect(screen.getByRole("button", { name: /^Show less/ })).toBeTruthy();
  });

  test("Show less keeps focus while the Doc locks and unlocks", () => {
    viewLines = editingLines = 5;
    function Lockable() {
      const [editable, setEditable] = useState(true);
      return (
        <>
          <button type="button" onClick={() => setEditable(!editable)}>
            lock
          </button>
          <Line editable={editable} />
        </>
      );
    }
    render(<Lockable />);
    fireEvent.focus(line());
    fireEvent.blur(line());
    const control = screen.getByRole("button", { name: /^Show less/ });
    act(() => control.focus());
    fireEvent.click(screen.getByRole("button", { name: "lock" }));
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(document.activeElement).toBe(control);
    fireEvent.click(screen.getByRole("button", { name: "lock" }));
    expect(document.activeElement).toBe(control);
  });
});
