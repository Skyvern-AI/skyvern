// @vitest-environment jsdom

import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import { RunEngine } from "@/api/types";
import { placeholders } from "../../helpContent";
import type { FileDownloadNode } from "../../nodes/FileDownloadNode/types";
import { urlMayBeGoogleDrive } from "../../workflowEditorUtils";
import type * as WorkflowEditorUtilsModule from "../../workflowEditorUtils";
import type {
  FileDownloadBlock,
  WorkflowApiResponse,
} from "../../../types/workflowTypes";

const mockNodes = new Map<
  string,
  | {
      id: string;
      type: string;
      parentId?: string;
      data?: Record<string, unknown>;
    }
  | undefined
>();
const mockEdges: Array<{ id: string; source: string; target: string }> = [];
const updateNodeData = vi.fn();

vi.mock("@xyflow/react", async () => {
  const actual =
    await vi.importActual<typeof import("@xyflow/react")>("@xyflow/react");
  return {
    ...actual,
    useReactFlow: () => ({
      getNode: (id: string) => mockNodes.get(id),
      updateNodeData,
    }),
    useNodesData: (id: string) => {
      const node = mockNodes.get(id);
      return node ? { id: node.id, type: node.type, data: node.data } : null;
    },
    useNodes: () => Array.from(mockNodes.values()),
    useEdges: () => mockEdges,
  };
});

vi.mock("../../workflowEditorUtils", async () => {
  const actual = await vi.importActual<
    typeof import("../../workflowEditorUtils")
  >("../../workflowEditorUtils");
  return {
    ...actual,
    isNodeInsideForLoop: () => false,
    getParentLoopSkipsOnFail: () => false,
  };
});

// Stub heavy components: WorkflowBlockInputTextarea, ParametersMultiSelect,
// ErrorCodeMappingEditor, ModelSelector, RunEngineSelector,
// BlockExecutionOptions. Each is replaced with a minimal stub that exposes
// the props the form passes so we can drive the form's contract without
// spinning up the full editor.
vi.mock("@/components/WorkflowBlockInputTextarea", () => ({
  WorkflowBlockInputTextarea: (props: {
    value: string;
    onChange: (value: string) => void;
    placeholder?: string;
    aiImprove?: { useCase?: string };
    name?: string;
    "aria-required"?: boolean;
    disabled?: boolean;
  }) => {
    // The useCase string is `workflow_editor.<block>.<field>` so we can
    // route assertions for AI-improved fields by field. For non-AI fields
    // we fall back to placeholder as a stable disambiguator.
    const aiField = props.aiImprove?.useCase?.split(".").pop();
    const testId =
      props.name === "sftpPrivateKey"
        ? "wbi-private-key"
        : aiField
          ? `wbi-${aiField}`
          : `wbi-ph-${props.placeholder}`;
    return (
      <textarea
        data-testid={testId}
        name={props.name}
        aria-required={props["aria-required"]}
        disabled={props.disabled}
        value={props.value}
        onChange={(event) => props.onChange(event.target.value)}
      />
    );
  },
}));

vi.mock("@/components/ModelSelector", () => ({
  ModelSelector: (props: {
    value: unknown;
    onChange: (value: string) => void;
  }) => (
    <select
      data-testid="model-selector"
      value={props.value === null ? "" : String(props.value)}
      onChange={(event) => props.onChange(event.target.value)}
    >
      <option value="">none</option>
      <option value="model-a">model-a</option>
    </select>
  ),
}));

vi.mock("@/components/EngineSelector", () => ({
  RunEngineSelector: (props: {
    value: unknown;
    onChange: (value: string) => void;
  }) => (
    <select
      data-testid="engine-selector"
      value={props.value === null ? "" : String(props.value)}
      onChange={(event) => props.onChange(event.target.value)}
    >
      <option value="">none</option>
      <option value="skyvern-1.0">skyvern-1.0</option>
      <option value="skyvern-2.0">skyvern-2.0</option>
    </select>
  ),
}));

vi.mock("@/components/HelpTooltip", () => ({
  HelpTooltip: () => <span data-testid="help-tooltip" />,
}));

vi.mock("@/routes/workflows/components/DriveFileCombobox", async () => {
  const { WorkflowBlockInputTextarea } =
    await import("@/components/WorkflowBlockInputTextarea");
  return {
    DriveFileInput: (props: {
      name: string;
      nodeId: string;
      value: string;
      onChange: (value: string) => void;
    }) => <WorkflowBlockInputTextarea {...props} />,
  };
});

vi.mock("@/routes/workflows/components/GoogleOAuthCredentialSelector", () => ({
  GoogleOAuthCredentialSelector: (props: {
    value: string;
    onChange: (value: string) => void;
    optional?: boolean;
  }) => (
    <button
      data-testid="google-oauth-credential-selector"
      data-value={props.value}
      data-optional={String(props.optional)}
      onClick={() => props.onChange("goac-source")}
    />
  ),
}));

vi.mock("../../nodes/TaskNode/ParametersMultiSelect", () => ({
  ParametersMultiSelect: (props: {
    parameters: Array<string>;
    onParametersChange: (next: Array<string>) => void;
    availableOutputParameters: Array<string>;
  }) => (
    <div data-testid="parameters-multi-select">
      <button
        data-testid="parameters-change"
        onClick={() => props.onParametersChange(["param_a"])}
      />
    </div>
  ),
}));

vi.mock("../../nodes/components/BlockExecutionOptions", () => ({
  BlockExecutionOptions: (props: {
    continueOnFailure: boolean;
    nextLoopOnFailure?: boolean;
    blockType: string;
    isInsideForLoop: boolean;
    onContinueOnFailureChange: (checked: boolean) => void;
    onNextLoopOnFailureChange: (checked: boolean) => void;
  }) => (
    <div
      data-testid="block-execution-options"
      data-continue={String(props.continueOnFailure)}
      data-block-type={props.blockType}
      data-inside-loop={String(props.isInsideForLoop)}
    >
      <button
        data-testid="continue-on-failure-toggle"
        onClick={() =>
          props.onContinueOnFailureChange(!props.continueOnFailure)
        }
      />
    </div>
  ),
}));

vi.mock("../../hooks/useSelectedCredentialTotpIdentifier", () => ({
  useSelectedCredentialTotpIdentifier: () => null,
}));

vi.mock("../../ErrorCodeMappingEditor", () => ({
  ErrorCodeMappingEditor: (props: {
    value: string;
    onChange: (value: string) => void;
    readOnly?: boolean;
  }) => (
    <textarea
      data-testid="error-code-mapping-editor"
      value={props.value}
      readOnly={props.readOnly}
      onChange={(event) => props.onChange(event.target.value)}
    />
  ),
}));

// shadcn Switch is a Radix primitive that depends on PointerEvent semantics
// not fully simulated in jsdom. The form only consumes `checked` +
// `onCheckedChange`, so a button is enough to exercise the toggle path.
vi.mock("@/components/ui/switch", () => ({
  Switch: (props: {
    "data-testid"?: string;
    checked: boolean;
    onCheckedChange: (checked: boolean) => void;
    disabled?: boolean;
  }) => (
    <button
      role="switch"
      aria-checked={props.checked}
      data-testid={props["data-testid"] ?? "error-code-mapping-switch"}
      disabled={props.disabled}
      onClick={() => props.onCheckedChange(!props.checked)}
    />
  ),
}));

// Force the Accordion content to always render so we can test advanced
// settings without needing to click the trigger. Mirrors the strategy from
// ValidationBlockForm.test.tsx where Radix collapses children when closed.
// AccordionItem keeps a DOM boundary so tests can assert which section a
// field was rendered into.
vi.mock("@/components/ui/accordion", () => {
  const Pass = ({ children }: { children?: ReactNode }) => <>{children}</>;
  return {
    Accordion: Pass,
    AccordionItem: ({
      value,
      children,
    }: {
      value?: string;
      children?: ReactNode;
    }) => <div data-testid={`accordion-item-${value}`}>{children}</div>,
    AccordionTrigger: ({ children }: { children?: ReactNode }) => (
      <button data-testid="accordion-trigger">{children}</button>
    ),
    AccordionContent: Pass,
  };
});

import { useSidebarSaveStateStore } from "@/store/SidebarSaveStateStore";
import { usePendingCommitsStore } from "@/store/PendingCommitsStore";
import { useWorkflowYamlEditorStore } from "@/store/WorkflowYamlEditorStore";
import { errorMappingExampleValue } from "../../nodes/types";
import { FileDownloadBlockForm } from "./FileDownloadBlockForm";

beforeEach(() => {
  vi.useFakeTimers();
  mockNodes.clear();
  mockEdges.length = 0;
  updateNodeData.mockReset();
  usePendingCommitsStore.setState({ commits: {} });
  useSidebarSaveStateStore.getState().reset();
});

afterEach(() => {
  useWorkflowYamlEditorStore.getState().setCommitInProgress(false);
  vi.useRealTimers();
  cleanup();
});

function setFileDownloadNode(
  id: string,
  overrides: Partial<FileDownloadNode["data"]> = {},
) {
  mockNodes.set(id, {
    id,
    type: "fileDownload",
    data: {
      debuggable: true,
      label: "file_download_1",
      url: "",
      navigationGoal: "",
      errorCodeMapping: "null",
      maxRetries: null,
      maxStepsOverride: null,
      downloadSuffix: null,
      editable: true,
      parameterKeys: [],
      totpVerificationUrl: null,
      totpIdentifier: null,
      continueOnFailure: false,
      disableCache: false,
      engine: RunEngine.SkyvernV1,
      model: null,
      downloadTimeout: null,
      downloadTarget: "website",
      ...overrides,
    },
  });
}

describe("FileDownloadBlockForm (SKY-9361)", () => {
  test("returns null for missing node", () => {
    const { container } = render(<FileDownloadBlockForm blockId="missing" />);
    expect(container.firstChild).toBeNull();
  });

  test("returns null for wrong node type", () => {
    mockNodes.set("d1", { id: "d1", type: "task", data: {} });
    const { container } = render(<FileDownloadBlockForm blockId="d1" />);
    expect(container.firstChild).toBeNull();
  });

  test("renders top-level url, navigationGoal, downloadTimeout", () => {
    setFileDownloadNode("d1", {
      url: "https://example.com/file.pdf",
      navigationGoal: "download the latest invoice",
      downloadTimeout: 90,
    });
    render(<FileDownloadBlockForm blockId="d1" />);

    expect(screen.getByText("URL")).toBeDefined();
    expect(screen.getByText("Download Goal")).toBeDefined();
    expect(screen.getByText("Download Timeout (sec)")).toBeDefined();
    expect(
      screen.getByText(
        "Once the file is downloaded, this block will complete.",
      ),
    ).toBeDefined();

    const navigationGoal = screen.getByTestId(
      "wbi-navigation_goal",
    ) as HTMLTextAreaElement;
    expect(navigationGoal.value).toBe("download the latest invoice");
  });

  test("renders Save files to defaulted to Keep in Skyvern without destination fields", () => {
    setFileDownloadNode("d1");
    render(<FileDownloadBlockForm blockId="d1" />);

    expect(screen.getByText("Save files to")).toBeDefined();
    expect(screen.getByText("Keep in Skyvern")).toBeDefined();
    expect(screen.queryByText("Prompt")).toBeNull();
    expect(screen.queryByText("S3 Bucket")).toBeNull();
    expect(screen.queryByText("Storage Account Name")).toBeNull();
    expect(screen.queryByText("Google Account")).toBeNull();
    expect(screen.queryByText("SFTP Host")).toBeNull();
  });

  test("hides a saved SFTP private key and preserves it when saving untouched", async () => {
    const privateKey = "saved-synthetic-key-marker";
    setFileDownloadNode("d1", {
      downloadTarget: "sftp",
      sftpPrivateKey: privateKey,
    });
    render(<FileDownloadBlockForm blockId="d1" />);

    expect(
      screen.getByText("A private key is saved and hidden."),
    ).toBeDefined();
    expect(document.body.textContent).not.toContain(privateKey);
    expect(screen.queryByTestId("wbi-private-key")).toBeNull();
    expect(updateNodeData).not.toHaveBeenCalled();

    const { getWorkflowBlocks } = await vi.importActual<
      typeof WorkflowEditorUtilsModule
    >("../../workflowEditorUtils");
    const [savedBlock] = getWorkflowBlocks(
      [mockNodes.get("d1") as unknown as FileDownloadNode],
      [],
    );
    expect(savedBlock).toHaveProperty("sftp_private_key", privateKey);
  });

  test("keeps SFTP private-key parameter references editable", () => {
    setFileDownloadNode("d1", {
      downloadTarget: "sftp",
      sftpPrivateKey: "{{ sftp_key }}",
    });
    render(<FileDownloadBlockForm blockId="d1" />);

    expect(
      (screen.getByTestId("wbi-private-key") as HTMLTextAreaElement).value,
    ).toBe("{{ sftp_key }}");
    expect(screen.queryByText("A private key is saved and hidden.")).toBeNull();
  });

  test("allows replacing a saved SFTP private key explicitly", () => {
    setFileDownloadNode("d1", {
      downloadTarget: "sftp",
      sftpPrivateKey: "saved-key",
    });
    const { rerender } = render(<FileDownloadBlockForm blockId="d1" />);

    fireEvent.click(screen.getByRole("button", { name: "Replace key" }));
    const keyField = screen.getByTestId(
      "wbi-private-key",
    ) as HTMLTextAreaElement;
    expect(keyField.value).toBe("");
    expect(updateNodeData).not.toHaveBeenCalled();

    updateNodeData.mockImplementationOnce(
      (id: string, updates: Record<string, unknown>) => {
        const node = mockNodes.get(id);
        if (node) node.data = { ...node.data, ...updates };
      },
    );
    fireEvent.change(keyField, { target: { value: "replacement-key" } });
    expect(updateNodeData).toHaveBeenCalledWith("d1", {
      sftpPrivateKey: "replacement-key",
    });

    rerender(<FileDownloadBlockForm blockId="d1" />);
    expect(
      (screen.getByTestId("wbi-private-key") as HTMLTextAreaElement).value,
    ).toBe("replacement-key");
  });

  test("resets the private-key draft when switching between download blocks", () => {
    setFileDownloadNode("d1", {
      downloadTarget: "sftp",
      sftpPrivateKey: "block-a-saved-key",
    });
    setFileDownloadNode("d2", {
      downloadTarget: "sftp",
      sftpPrivateKey: "block-b-saved-key",
    });
    const { rerender } = render(<FileDownloadBlockForm blockId="d1" />);

    fireEvent.click(screen.getByRole("button", { name: "Replace key" }));
    fireEvent.change(screen.getByTestId("wbi-private-key"), {
      target: { value: "block-a-replacement-draft" },
    });

    rerender(<FileDownloadBlockForm blockId="d2" />);
    expect(
      screen.getByText("A private key is saved and hidden."),
    ).toBeDefined();
    expect(screen.queryByTestId("wbi-private-key")).toBeNull();
    expect(document.body.textContent).not.toContain(
      "block-a-replacement-draft",
    );

    rerender(<FileDownloadBlockForm blockId="d1" />);
    expect(
      screen.getByText("A private key is saved and hidden."),
    ).toBeDefined();
    expect(screen.queryByTestId("wbi-private-key")).toBeNull();
    expect(document.body.textContent).not.toContain(
      "block-a-replacement-draft",
    );
  });

  test("resets the private-key draft after an external value change", () => {
    setFileDownloadNode("d1", {
      downloadTarget: "sftp",
      sftpPrivateKey: "saved-key",
    });
    const { rerender } = render(<FileDownloadBlockForm blockId="d1" />);

    fireEvent.click(screen.getByRole("button", { name: "Replace key" }));
    fireEvent.change(screen.getByTestId("wbi-private-key"), {
      target: { value: "local-replacement-draft" },
    });

    setFileDownloadNode("d1", {
      downloadTarget: "sftp",
      sftpPrivateKey: "restored-key",
    });
    rerender(<FileDownloadBlockForm blockId="d1" />);

    expect(
      screen.getByText("A private key is saved and hidden."),
    ).toBeDefined();
    expect(screen.queryByTestId("wbi-private-key")).toBeNull();
    expect(document.body.textContent).not.toContain("local-replacement-draft");
  });

  test("allows removing a saved SFTP private key explicitly", () => {
    setFileDownloadNode("d1", {
      downloadTarget: "sftp",
      sftpPrivateKey: "saved-key",
    });
    render(<FileDownloadBlockForm blockId="d1" />);

    fireEvent.click(screen.getByRole("button", { name: "Remove key" }));
    expect(updateNodeData).toHaveBeenCalledWith("d1", { sftpPrivateKey: "" });
  });

  test("keeps a saved key hidden when removal is rejected during a YAML commit", () => {
    setFileDownloadNode("d1", {
      downloadTarget: "sftp",
      sftpPrivateKey: "saved-key",
    });
    render(<FileDownloadBlockForm blockId="d1" />);
    useWorkflowYamlEditorStore.getState().setCommitInProgress(true);

    fireEvent.click(screen.getByRole("button", { name: "Remove key" }));

    expect(
      screen.getByText("A private key is saved and hidden."),
    ).toBeDefined();
    expect(screen.queryByTestId("wbi-private-key")).toBeNull();
    expect(updateNodeData).not.toHaveBeenCalled();
  });

  test("warns that a first block with no URL has nowhere to download from", () => {
    setFileDownloadNode("d1", { downloadTarget: "sftp", url: "" });
    render(<FileDownloadBlockForm blockId="d1" />);

    expect(
      screen.getByText(
        "Nothing runs before this block, so it needs a URL to start from.",
      ),
    ).toBeDefined();

    cleanup();
    setFileDownloadNode("d2", {
      downloadTarget: "sftp",
      url: "https://example.com/invoices",
    });
    render(<FileDownloadBlockForm blockId="d2" />);

    expect(
      screen.queryByText(
        "Nothing runs before this block, so it needs a URL to start from.",
      ),
    ).toBeNull();

    cleanup();
    mockNodes.set("http", {
      id: "http",
      type: "http_request",
      data: { label: "http_request_1" },
    });
    mockEdges.push({ id: "http-d3", source: "http", target: "d3" });
    setFileDownloadNode("d3", { downloadTarget: "sftp", url: "" });
    render(<FileDownloadBlockForm blockId="d3" />);

    expect(
      screen.getByText(
        "Nothing runs before this block, so it needs a URL to start from.",
      ),
    ).toBeDefined();

    cleanup();
    setFileDownloadNode("d4", {
      downloadTarget: "sftp",
      url: "",
      sftpSourcePath: "/reports/report.csv",
    });
    render(<FileDownloadBlockForm blockId="d4" />);

    expect(
      screen.queryByText(
        "Nothing runs before this block, so it needs a URL to start from.",
      ),
    ).toBeNull();
  });

  test("classifies predecessors by whether they reach BaseTaskBlock.execute", () => {
    // None of these reach BaseTaskBlock.execute as the first block, whatever they
    // subclass: HumanInteractionBlock overrides execute and never calls up,
    // ValidationBlock terminates at task order 0, DownloadToS3Block fetches over HTTP.
    const warning =
      "Nothing runs before this block, so it needs a URL to start from.";
    const cases: Array<[string, Record<string, unknown>, boolean]> = [
      ["validation", {}, true],
      ["human_interaction", {}, true],
      ["download", { url: "https://example.com/a.pdf" }, true],
      ["task", {}, false],
    ];

    for (const [type, extra, warns] of cases) {
      cleanup();
      mockEdges.length = 0;
      mockNodes.clear();
      mockNodes.set("p", {
        id: "p",
        type,
        data: { label: `${type}_1`, ...extra },
      });
      mockEdges.push({ id: "p-d1", source: "p", target: "d1" });
      setFileDownloadNode("d1", { downloadTarget: "sftp", url: "" });
      render(<FileDownloadBlockForm blockId="d1" />);

      expect(screen.queryByText(warning) !== null).toBe(warns);
    }
  });

  test("sees a browser task nested inside a preceding loop", () => {
    mockNodes.set("loop", { id: "loop", type: "loop", data: { label: "l1" } });
    mockNodes.set("inner", {
      id: "inner",
      type: "navigation",
      parentId: "loop",
      data: { label: "n1", engine: RunEngine.SkyvernV1 },
    });
    mockEdges.push({ id: "loop-d1", source: "loop", target: "d1" });
    setFileDownloadNode("d1", { downloadTarget: "sftp", url: "" });
    render(<FileDownloadBlockForm blockId="d1" />);

    expect(
      screen.queryByText(
        "Nothing runs before this block, so it needs a URL to start from.",
      ),
    ).toBeNull();
  });

  test.each([
    "https://drive.google.com/file/d/abc123/view",
    "https://drive.google.com/open?id=abc123",
    "https://drive.google.com/uc?id=abc123&export=download",
  ])(
    "keeps the warning when the only predecessor downloads from Drive: %s",
    (url) => {
      // That predecessor is served by the Drive API and never opens the browser, so the
      // block after it is still the first browser task and needs its own URL.
      setFileDownloadNode("drive", {
        downloadTarget: "sftp",
        url,
        googleCredentialId: "goac-existing",
      });
      mockEdges.push({ id: "drive-d1", source: "drive", target: "d1" });
      setFileDownloadNode("d1", { downloadTarget: "sftp", url: "" });
      render(<FileDownloadBlockForm blockId="d1" />);

      expect(
        screen.getByText(
          "Nothing runs before this block, so it needs a URL to start from.",
        ),
      ).toBeDefined();

      cleanup();
      setFileDownloadNode("drive", {
        downloadTarget: "sftp",
        url: "https://docs.google.com/document/d/doc123/edit",
        googleCredentialId: "goac-existing",
      });
      render(<FileDownloadBlockForm blockId="d1" />);

      expect(
        screen.getByText(
          "Nothing runs before this block, so it needs a URL to start from.",
        ),
      ).toBeDefined();

      cleanup();
      setFileDownloadNode("drive", {
        downloadTarget: "sftp",
        url: "https://example.com/invoices",
        googleCredentialId: "goac-existing",
      });
      render(<FileDownloadBlockForm blockId="d1" />);

      expect(
        screen.queryByText(
          "Nothing runs before this block, so it needs a URL to start from.",
        ),
      ).toBeNull();
    },
  );

  test("hides the Google Drive source account for an SFTP block downloading from a website", () => {
    setFileDownloadNode("d1", {
      downloadTarget: "sftp",
      url: "https://example.com/invoices",
    });
    render(<FileDownloadBlockForm blockId="d1" />);

    expect(screen.getByText("SFTP Host")).toBeDefined();
    expect(screen.getByText("(Optional) Host Key")).toBeDefined();
    expect(screen.getByText("(Optional) Remote Directory")).toBeDefined();
    expect(
      document
        .querySelector('[name="sftpHostKey"]')
        ?.getAttribute("aria-required"),
    ).toBe("false");
    expect(
      screen.queryByText("Google Drive Source Account (Optional)"),
    ).toBeNull();
  });

  test("keeps the SFTP source under Advanced Settings instead of its own top-level section", () => {
    setFileDownloadNode("d1", { sftpSourcePath: "/reports/report.csv" });
    render(<FileDownloadBlockForm blockId="d1" />);

    const advanced = screen.getByTestId("accordion-item-advanced");
    expect(screen.queryByTestId("accordion-item-sftp-source")).toBeNull();
    expect(advanced.contains(screen.getByText("SFTP Source Path"))).toBe(true);
    // The connection the source reads over belongs with the source path.
    expect(advanced.contains(screen.getByText("SFTP Host (Source)"))).toBe(
      true,
    );
    // ...but a reshaped top-level form still has to explain itself.
    expect(
      screen.getByText(
        "This block reads from SFTP, configured under Advanced Settings, so it does not need a URL.",
      ),
    ).toBeDefined();
  });

  test("keeps SFTP connection fields beside Save files to when SFTP is the destination", () => {
    setFileDownloadNode("d1", {
      downloadTarget: "sftp",
      sftpSourcePath: "/reports/report.csv",
    });
    render(<FileDownloadBlockForm blockId="d1" />);

    const advanced = screen.getByTestId("accordion-item-advanced");
    const host = screen.getByText("SFTP Host (Source and Destination)");
    expect(advanced.contains(host)).toBe(false);
    expect(advanced.contains(screen.getByText("SFTP Source Path"))).toBe(true);
    // Rendered once, not duplicated across both placements.
    expect(document.querySelectorAll('[name="sftpHost"]').length).toBe(1);
  });

  test("offers SFTP source fields and requires its host key", () => {
    setFileDownloadNode("d1", {
      downloadTarget: "website",
      sftpSourcePath: "/reports/report.csv",
    });
    render(<FileDownloadBlockForm blockId="d1" />);

    expect(screen.getByText("SFTP Host (Source)")).toBeDefined();
    expect(screen.getByText("SFTP Source Path")).toBeDefined();
    expect(
      screen.getByText("Host Key (Required for SFTP source)"),
    ).toBeDefined();
    expect(screen.queryByText("Download Goal")).toBeNull();
    expect(screen.queryByText("Download Timeout (sec)")).toBeNull();
    expect(
      document
        .querySelector('[name="sftpHostKey"]')
        ?.getAttribute("aria-required"),
    ).toBe("true");
    expect(screen.queryByText("(Optional) Remote Directory")).toBeNull();
  });

  test("hides the Drive source account when an SFTP path is set", () => {
    setFileDownloadNode("d1", {
      downloadTarget: "sftp",
      url: "https://drive.google.com/file/d/example/view",
      googleCredentialId: "goac-existing",
      sftpSourcePath: "/reports/report.csv",
    });
    render(<FileDownloadBlockForm blockId="d1" />);

    expect(
      screen.queryByText("Google Drive Source Account (Optional)"),
    ).toBeNull();
    expect(
      document
        .querySelector('[name="sftpHostKey"]')
        ?.getAttribute("aria-required"),
    ).toBe("true");
  });

  test("edits the SFTP source path", () => {
    setFileDownloadNode("d1");
    render(<FileDownloadBlockForm blockId="d1" />);

    fireEvent.change(screen.getByTestId("wbi-ph-/path/to/file"), {
      target: { value: "/reports/report.csv" },
    });

    expect(updateNodeData).toHaveBeenCalledWith("d1", {
      sftpSourcePath: "/reports/report.csv",
    });
  });

  test.each([
    "https://drive.google.com/file/d/abc123/view",
    "https://drive.google.com/open?id=abc123",
    "https://drive.google.com/uc?id=abc123&export=download",
  ])(
    "offers the Google Drive source account for an SFTP block with Drive link %s",
    (url) => {
      setFileDownloadNode("d1", {
        downloadTarget: "sftp",
        url,
      });
      render(<FileDownloadBlockForm blockId="d1" />);

      expect(
        screen.getByText("Google Drive Source Account (Optional)"),
      ).toBeDefined();
    },
  );

  test("does not treat a URL containing the Drive hostname as a Drive link", () => {
    setFileDownloadNode("d1", {
      downloadTarget: "sftp",
      url: "https://example.com/drive.google.com/file/d/abc123/view",
    });
    render(<FileDownloadBlockForm blockId="d1" />);

    expect(
      screen.queryByText("Google Drive Source Account (Optional)"),
    ).toBeNull();
  });

  test.each([
    ["https://drive.google.com/file/d/abc123/view", true],
    ["abc123_-XYZ", true],
    ["https://DRIVE.GOOGLE.COM/file/d/abc123/view", true],
    ["https://drive.google.com/file/u/1/d/abc123/view", true],
    ["https://drive.google.com/open?id=abc123", true],
    ["https://drive.google.com/uc?id=abc123&export=download", true],
    ["https://drive.google.com/open?id=&id=abc123", true],
    ["https://drive.google.com/open?id=abc123&id=def456", false],
    ["https://drive.google.com/open?id=abc.123", false],
    ["https://docs.google.com/open?id=abc123", false],
    ["https://docs.google.com/document/d/doc123/edit", true],
    ["https://docs.google.com/document/u/1/d/doc123/edit?tab=t.0", true],
    ["https://docs.google.com/document/d/example123/edit", true],
    ["https://example.com/drive.google.com/file/d/abc123/view", false],
    ["https://docs.google.com/document/d/e/2PACX-public/pub", false],
    ["https://docs.google.com/spreadsheets/d/sheet123/edit", false],
    ["https://docs.google.com/document/d/doc123.evil/edit", false],
    ["https://drive.google.com/file/d/abc123.evil/view", false],
  ])("classifies Drive source %s as %s", (url, expected) => {
    expect(urlMayBeGoogleDrive(url)).toBe(expected);
  });

  test("selects a Google Drive source account for SFTP delivery", () => {
    setFileDownloadNode("d1", {
      downloadTarget: "sftp",
      googleCredentialId: "goac-existing",
    });
    render(<FileDownloadBlockForm blockId="d1" />);

    expect(
      screen.getByText("Google Drive Source Account (Optional)"),
    ).toBeDefined();
    const selector = screen.getByTestId("google-oauth-credential-selector");
    expect(selector.dataset.value).toBe("goac-existing");
    expect(selector.dataset.optional).toBe("true");
    fireEvent.click(selector);

    expect(updateNodeData).toHaveBeenCalledWith("d1", {
      googleCredentialId: "goac-source",
    });
  });

  test("editing url propagates", () => {
    setFileDownloadNode("d1");
    render(<FileDownloadBlockForm blockId="d1" />);

    const urlInput = screen.getByTestId("wbi-ph-https://");
    fireEvent.change(urlInput, {
      target: { value: "https://example.com/" },
    });

    expect(updateNodeData).toHaveBeenCalledWith("d1", {
      url: "https://example.com/",
    });
  });

  test("editing navigationGoal propagates", () => {
    setFileDownloadNode("d1");
    render(<FileDownloadBlockForm blockId="d1" />);

    fireEvent.change(screen.getByTestId("wbi-navigation_goal"), {
      target: { value: "Download the file" },
    });

    expect(updateNodeData).toHaveBeenCalledWith("d1", {
      navigationGoal: "Download the file",
    });
  });

  test("editing downloadTimeout writes the number", () => {
    setFileDownloadNode("d1");
    render(<FileDownloadBlockForm blockId="d1" />);

    const timeoutInput = screen.getByPlaceholderText("120") as HTMLInputElement;
    fireEvent.change(timeoutInput, { target: { value: "60" } });

    expect(updateNodeData).toHaveBeenCalledWith("d1", { downloadTimeout: 60 });
  });

  test("clearing downloadTimeout writes null", () => {
    setFileDownloadNode("d1", { downloadTimeout: 90 });
    render(<FileDownloadBlockForm blockId="d1" />);

    const timeoutInput = screen.getByPlaceholderText("120") as HTMLInputElement;
    fireEvent.change(timeoutInput, { target: { value: "" } });

    // The legacy falsy-check silently dropped the clear; new behavior
    // accepts empty input as "remove the override".
    expect(updateNodeData).toHaveBeenCalledWith("d1", {
      downloadTimeout: null,
    });
  });

  test("typing 0 writes 0 (no longer a silent-drop)", () => {
    setFileDownloadNode("d1");
    render(<FileDownloadBlockForm blockId="d1" />);

    const timeoutInput = screen.getByPlaceholderText("120") as HTMLInputElement;
    fireEvent.change(timeoutInput, { target: { value: "0" } });

    expect(updateNodeData).toHaveBeenCalledWith("d1", { downloadTimeout: 0 });
  });

  test("editing maxStepsOverride writes the number", () => {
    setFileDownloadNode("d1");
    render(<FileDownloadBlockForm blockId="d1" />);

    const maxStepsInput = screen.getByPlaceholderText(
      "Default: 10",
    ) as HTMLInputElement;
    fireEvent.change(maxStepsInput, { target: { value: "25" } });

    expect(updateNodeData).toHaveBeenCalledWith("d1", {
      maxStepsOverride: 25,
    });
  });

  test("clearing maxStepsOverride writes null", () => {
    setFileDownloadNode("d1", { maxStepsOverride: 25 });
    render(<FileDownloadBlockForm blockId="d1" />);

    const maxStepsInput = screen.getByPlaceholderText(
      "Default: 10",
    ) as HTMLInputElement;
    fireEvent.change(maxStepsInput, { target: { value: "" } });

    expect(updateNodeData).toHaveBeenCalledWith("d1", {
      maxStepsOverride: null,
    });
  });

  test("toggling errorCodeMapping switch on inserts the example JSON", () => {
    setFileDownloadNode("d1", { errorCodeMapping: "null" });
    render(<FileDownloadBlockForm blockId="d1" />);

    fireEvent.click(screen.getByTestId("error-code-mapping-switch"));

    expect(updateNodeData).toHaveBeenCalledWith("d1", {
      errorCodeMapping: JSON.stringify(errorMappingExampleValue, null, 2),
    });
  });

  test("toggling errorCodeMapping switch off restores 'null'", () => {
    setFileDownloadNode("d1", {
      errorCodeMapping: JSON.stringify(errorMappingExampleValue, null, 2),
    });
    render(<FileDownloadBlockForm blockId="d1" />);

    fireEvent.click(screen.getByTestId("error-code-mapping-switch"));

    expect(updateNodeData).toHaveBeenCalledWith("d1", {
      errorCodeMapping: "null",
    });
  });

  test("editing downloadSuffix propagates", () => {
    setFileDownloadNode("d1");
    render(<FileDownloadBlockForm blockId="d1" />);

    const suffixInput = screen.getByTestId(
      `wbi-ph-${placeholders["download"]["downloadSuffix"]}`,
    );
    fireEvent.change(suffixInput, { target: { value: "invoice-2024" } });

    expect(updateNodeData).toHaveBeenCalledWith("d1", {
      downloadSuffix: "invoice-2024",
    });
  });

  test("editing totpIdentifier propagates", () => {
    setFileDownloadNode("d1");
    render(<FileDownloadBlockForm blockId="d1" />);

    const totpInput = screen.getByTestId(
      "wbi-ph-Add an ID that links your TOTP to the block",
    );
    fireEvent.change(totpInput, { target: { value: "my-totp-id" } });

    expect(updateNodeData).toHaveBeenCalledWith("d1", {
      totpIdentifier: "my-totp-id",
    });
  });

  test("editing totpVerificationUrl propagates", () => {
    setFileDownloadNode("d1");
    render(<FileDownloadBlockForm blockId="d1" />);

    const totpUrlInput = screen.getByTestId("wbi-ph-Provide your 2FA endpoint");
    fireEvent.change(totpUrlInput, {
      target: { value: "https://totp.example.com/" },
    });

    expect(updateNodeData).toHaveBeenCalledWith("d1", {
      totpVerificationUrl: "https://totp.example.com/",
    });
  });

  test("non-editable: edits do not propagate", () => {
    setFileDownloadNode("d1", { editable: false });
    render(<FileDownloadBlockForm blockId="d1" />);

    fireEvent.change(screen.getByTestId("wbi-navigation_goal"), {
      target: { value: "blocked" },
    });
    fireEvent.click(screen.getByTestId("error-code-mapping-switch"));

    expect(updateNodeData).not.toHaveBeenCalled();
  });

  test("registers/unregisters commit", () => {
    setFileDownloadNode("d1");
    const { unmount } = render(<FileDownloadBlockForm blockId="d1" />);
    expect(usePendingCommitsStore.getState().commits["d1"]).toBeDefined();
    unmount();
    expect(usePendingCommitsStore.getState().commits["d1"]).toBeUndefined();
  });

  test("flush via PendingCommitsStore returns true", () => {
    setFileDownloadNode("d1");
    render(<FileDownloadBlockForm blockId="d1" />);

    let ok = false;
    act(() => {
      ok = usePendingCommitsStore.getState().flush("d1");
    });
    expect(ok).toBe(true);
  });
});

describe("file download serialization", () => {
  test("omits destination fields for website downloads in saved and exported YAML", async () => {
    const { convert, getWorkflowBlocks } = await vi.importActual<
      typeof WorkflowEditorUtilsModule
    >("../../workflowEditorUtils");
    const destinationFields = [
      "download_target",
      "path",
      "prompt",
      "continue_on_empty",
      "s3_bucket",
      "aws_access_key_id",
      "aws_secret_access_key",
      "region_name",
      "endpoint_url",
      "azure_storage_account_name",
      "azure_storage_account_key",
      "azure_blob_container_name",
      "google_credential_id",
      "google_drive_folder_id",
      "sftp_host",
      "sftp_port",
      "sftp_username",
      "sftp_password",
      "sftp_private_key",
      "sftp_private_key_passphrase",
      "sftp_remote_path",
      "sftp_host_key",
    ];

    setFileDownloadNode("d1", {
      downloadTarget: "website",
      path: "{{ workflow_run_id }}",
      prompt: "stale prompt",
      s3Bucket: "stale-s3",
      azureBlobContainerName: "stale-azure",
      googleDriveFolderId: "stale-google",
      sftpHost: "stale-sftp",
      continueOnEmpty: true,
    });
    const node = mockNodes.get("d1") as FileDownloadNode;
    const [savedBlock] = getWorkflowBlocks([node], []);

    const apiBlock = {
      ...savedBlock,
      parameters: [],
      output_parameter: {},
      download_target: "website",
      path: "{{ workflow_run_id }}",
      prompt: "stale prompt",
      s3_bucket: "stale-s3",
      azure_blob_container_name: "stale-azure",
      google_drive_folder_id: "stale-google",
      sftp_host: "stale-sftp",
      continue_on_empty: true,
    } as unknown as FileDownloadBlock;
    const exportedBlock = convert({
      workflow_definition: {
        version: 2,
        parameters: [],
        blocks: [apiBlock],
      },
    } as unknown as WorkflowApiResponse).workflow_definition.blocks[0];

    for (const field of destinationFields) {
      expect(savedBlock).not.toHaveProperty(field);
      expect(exportedBlock).not.toHaveProperty(field);
    }
  });

  test.each<[string | null | undefined]>([[""], [null], [undefined]])(
    "serializes an unset s3 endpoint (%j) as null, never an empty string",
    async (endpointUrl) => {
      const { getWorkflowBlocks } = await vi.importActual<
        typeof WorkflowEditorUtilsModule
      >("../../workflowEditorUtils");

      setFileDownloadNode("d1", {
        downloadTarget: "s3",
        s3Bucket: "bucket",
        endpointUrl,
      });
      const node = mockNodes.get("d1") as FileDownloadNode;
      const [savedBlock] = getWorkflowBlocks([node], []);

      // botocore raises "Invalid endpoint:" on "", so an unset endpoint must round-trip
      // as null and let the backend fall back to AWS S3.
      expect(savedBlock).toHaveProperty("endpoint_url", null);
    },
  );

  test.each(["s3", "azure", "sftp"] as const)(
    "preserves a Google Drive source credential for %s delivery",
    async (downloadTarget) => {
      const { convert, getWorkflowBlocks } = await vi.importActual<
        typeof WorkflowEditorUtilsModule
      >("../../workflowEditorUtils");
      setFileDownloadNode("d1", {
        downloadTarget,
        googleCredentialId: "goac-source",
        s3Bucket: "bucket",
        awsAccessKeyId: "access-key",
        awsSecretAccessKey: "secret-key",
        azureStorageAccountName: "account",
        azureStorageAccountKey: "account-key",
        azureBlobContainerName: "container",
        sftpHost: "sftp.example.com",
        sftpUsername: "skyvern",
        sftpPassword: "password",
      });
      const node = mockNodes.get("d1") as FileDownloadNode;
      const [savedBlock] = getWorkflowBlocks([node], []);

      const apiBlock = {
        ...savedBlock,
        parameters: [],
        output_parameter: {},
      } as unknown as FileDownloadBlock;
      const exportedBlock = convert({
        workflow_definition: {
          version: 2,
          parameters: [],
          blocks: [apiBlock],
        },
      } as unknown as WorkflowApiResponse).workflow_definition.blocks[0];

      expect(savedBlock).toHaveProperty("google_credential_id", "goac-source");
      expect(exportedBlock).toHaveProperty(
        "google_credential_id",
        "goac-source",
      );
    },
  );
});
