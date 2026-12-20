// @vitest-environment jsdom

import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import { useState } from "react";
import { ReactFlowProvider } from "@xyflow/react";
import { WorkflowBlockInputTextarea } from "@/components/WorkflowBlockInputTextarea";
import {
  clearDeferredEdits,
  deferredEdits,
} from "@/hooks/useDeferredLockedEdit";
import { WorkflowScopeContext } from "@/routes/workflows/editor/WorkflowScopeContext";

import type { GoogleOAuthCredential } from "@/api/types";
import {
  beginSaveTransaction,
  beginEmberAcceptance,
  finishEmberAcceptance,
  createYamlCommitOwner,
  finishSaveTransaction,
  useWorkflowYamlEditorStore,
} from "@/store/WorkflowYamlEditorStore";

import { GoogleOAuthCredentialSelector } from "./GoogleOAuthCredentialSelector";

const mocks = vi.hoisted(() => ({
  useGoogleOAuthCredentials: vi.fn(),
}));

vi.mock("@/hooks/useIntegrationCatalogQuery", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  useIntegrationAppNames: () => [],
}));
vi.mock("@/hooks/useGoogleOAuthCredentials", async (importActual) => {
  const actual =
    await importActual<typeof import("@/hooks/useGoogleOAuthCredentials")>();
  return {
    ...actual,
    useGoogleOAuthCredentials: mocks.useGoogleOAuthCredentials,
  };
});

const driveScope = "https://www.googleapis.com/auth/drive";

function googleCredential(id: string): GoogleOAuthCredential {
  return {
    id,
    organization_id: "org_1",
    credential_name: "Primary Drive",
    state: "active",
    scopes_granted: [driveScope],
    email_address: `${id}@gmail.test`,
    created_at: "2026-08-11T00:00:00Z",
    modified_at: "2026-08-11T00:00:00Z",
  };
}

function DeferredCredentialHarness({
  autoFillFirst,
}: {
  autoFillFirst: boolean;
}) {
  const [value, setValue] = useState("");
  return (
    <ReactFlowProvider>
      <WorkflowScopeContext.Provider
        value={{ workflowId: "workflow-test", readOnly: false }}
      >
        <GoogleOAuthCredentialSelector
          nodeId="d1"
          value={value}
          onChange={setValue}
          requiredScopes={[driveScope]}
        />
        {autoFillFirst && (
          <WorkflowBlockInputTextarea
            name="credentialId:google"
            nodeId="d1"
            value={value}
            onChange={setValue}
            hideActions
          />
        )}
        <output data-testid="saved-credential">{value}</output>
      </WorkflowScopeContext.Provider>
    </ReactFlowProvider>
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  clearDeferredEdits();
  useWorkflowYamlEditorStore.setState(
    useWorkflowYamlEditorStore.getInitialState(),
  );
  mocks.useGoogleOAuthCredentials.mockReturnValue({
    credentials: [googleCredential("goac-connected")],
    isLoading: false,
    isFetching: false,
    error: null,
  });
});

afterEach(() => {
  cleanup();
  clearDeferredEdits();
  vi.useRealTimers();
  useWorkflowYamlEditorStore.setState(
    useWorkflowYamlEditorStore.getInitialState(),
  );
});

describe("GoogleOAuthCredentialSelector", () => {
  test.each([
    ["save", false],
    ["save", true],
    ["copilot", false],
    ["copilot", true],
  ] as const)(
    "preserves a buffered template after %s unlock (auto-fill first: %s)",
    (lock, autoFillFirst) => {
      vi.useFakeTimers();
      mocks.useGoogleOAuthCredentials.mockReturnValue({
        credentials: [],
        isLoading: false,
        isFetching: true,
        error: null,
      });
      const view = render(
        <DeferredCredentialHarness autoFillFirst={autoFillFirst} />,
      );
      if (!autoFillFirst) {
        fireEvent.click(screen.getByRole("combobox"));
        fireEvent.click(screen.getByText("Use template expression"));
      }
      const userValue = "{{ chosen_credential }}";
      fireEvent.change(screen.getByRole("textbox"), {
        target: { value: userValue },
      });
      let releaseLock: () => void;
      act(() => {
        if (lock === "save") {
          const owner = createYamlCommitOwner("workflow-test");
          useWorkflowYamlEditorStore.setState({ editorOwner: owner });
          expect(beginSaveTransaction(owner)).toBe(true);
          releaseLock = () => finishSaveTransaction(owner);
        } else {
          const token = beginEmberAcceptance();
          expect(token).not.toBeNull();
          releaseLock = () => finishEmberAcceptance(token!);
        }
      });
      const deferKey = JSON.stringify([
        "workflow-test",
        "d1",
        "credentialId:google",
      ]);
      expect(deferredEdits.get(deferKey)?.value).toBe(userValue);
      mocks.useGoogleOAuthCredentials.mockReturnValue({
        credentials: [googleCredential("goac-connected")],
        isLoading: false,
        isFetching: false,
        error: null,
      });
      view.rerender(
        <DeferredCredentialHarness autoFillFirst={autoFillFirst} />,
      );
      act(() => vi.advanceTimersByTime(300));
      expect(screen.getByTestId("saved-credential").textContent).toBe("");

      act(() => releaseLock());
      act(() => vi.advanceTimersByTime(300));

      expect(screen.getByTestId("saved-credential").textContent).toBe(
        userValue,
      );
      expect(
        (screen.getAllByRole("textbox")[0] as HTMLTextAreaElement).value,
      ).toBe(userValue);
      expect(deferredEdits.has(deferKey)).toBe(false);
    },
  );

  test("auto-fills credentials loaded during a save only after unlocking", () => {
    const onChange = vi.fn();
    const owner = createYamlCommitOwner("workflow-test");
    useWorkflowYamlEditorStore.setState({ editorOwner: owner });
    expect(beginSaveTransaction(owner)).toBe(true);
    mocks.useGoogleOAuthCredentials.mockReturnValue({
      credentials: [],
      isLoading: true,
      isFetching: true,
      error: null,
    });
    const selector = (value = "") => (
      <GoogleOAuthCredentialSelector
        nodeId="d1"
        value={value}
        onChange={onChange}
        requiredScopes={[driveScope]}
      />
    );
    const { rerender } = render(selector());
    mocks.useGoogleOAuthCredentials.mockReturnValue({
      credentials: [googleCredential("goac-connected")],
      isLoading: false,
      isFetching: false,
      error: null,
    });
    rerender(selector());
    expect(onChange).not.toHaveBeenCalled();

    act(() => finishSaveTransaction(owner));
    expect(onChange).toHaveBeenCalledExactlyOnceWith("goac-connected");
    rerender(selector("goac-connected"));
    act(() => {
      expect(beginSaveTransaction(owner)).toBe(true);
    });
    act(() => finishSaveTransaction(owner));
    expect(onChange).toHaveBeenCalledTimes(1);
  });

  test("keeps an optional credential empty when connected accounts exist", () => {
    const onChange = vi.fn();

    render(
      <GoogleOAuthCredentialSelector
        nodeId="d1"
        value=""
        onChange={onChange}
        requiredScopes={[driveScope]}
        optional
      />,
    );

    expect(onChange).not.toHaveBeenCalled();
  });

  test("can clear an optional selected account", () => {
    const onChange = vi.fn();

    render(
      <GoogleOAuthCredentialSelector
        nodeId="d1"
        value="goac-connected"
        onChange={onChange}
        requiredScopes={[driveScope]}
        optional
      />,
    );

    fireEvent.click(screen.getByRole("combobox"));
    fireEvent.click(screen.getByText("No Google account"));

    expect(onChange).toHaveBeenCalledWith("");
  });
});

test("does not resurrect an unblurred template after switching back to the account picker", () => {
  vi.useFakeTimers();
  mocks.useGoogleOAuthCredentials.mockReturnValue({
    credentials: [],
    isLoading: false,
    isFetching: true,
    error: null,
  });
  render(<DeferredCredentialHarness autoFillFirst={false} />);
  fireEvent.click(screen.getByRole("combobox"));
  fireEvent.click(screen.getByText("Use template expression"));
  fireEvent.change(screen.getByRole("textbox"), {
    target: { value: "{{ discarded_credential }}" },
  });
  expect(screen.getByTestId("saved-credential").textContent).toBe("");
  fireEvent.click(screen.getByRole("button", { name: "Use account picker" }));
  fireEvent.click(screen.getByRole("combobox"));
  fireEvent.click(screen.getByText("Use template expression"));
  act(() => vi.advanceTimersByTime(300));
  expect((screen.getByRole("textbox") as HTMLTextAreaElement).value).toBe("");
  expect(screen.getByTestId("saved-credential").textContent).toBe("");
});

test("for Gmail sending, offers only accounts the server says can send and flags a saved one that cannot", () => {
  const sendScope = "https://www.googleapis.com/auth/gmail.send";
  const account = (id: string, name: string, canSend: boolean) => ({
    ...googleCredential(id),
    credential_name: name,
    scopes_granted: [sendScope],
    gmail_send_ready: canSend,
  });
  mocks.useGoogleOAuthCredentials.mockReturnValue({
    credentials: [
      account("goac-send", "Reports sender", true),
      account("goac-saved", "Unverified sender", false),
    ],
    isLoading: false,
    isFetching: false,
    error: null,
  });
  const onChange = vi.fn();
  render(
    <GoogleOAuthCredentialSelector
      nodeId="d1"
      value="goac-saved"
      onChange={onChange}
      requiredScopes={[sendScope]}
      gmailSendOnly
    />,
  );

  expect(screen.getByText(/cannot send email/)).toBeDefined();
  fireEvent.click(screen.getByRole("combobox"));
  expect(screen.getByText("Reports sender")).toBeDefined();
  expect(screen.queryByText("Unverified sender")).toBeNull();
  expect(onChange).not.toHaveBeenCalled();
});

test("combines native and additional accounts without changing the selected source automatically", () => {
  const onChange = vi.fn();
  const onSelect = vi.fn();
  mocks.useGoogleOAuthCredentials.mockReturnValue({
    credentials: [
      {
        ...googleCredential("goac-connected"),
        email_address: "SYNTHETIC_EMAIL_LABEL",
      },
    ],
    isLoading: false,
    isFetching: false,
    error: null,
  });
  const options = [
    { id: "nc_synthetic", label: "Gmail account · connected yesterday" },
  ];
  const { rerender } = render(
    <GoogleOAuthCredentialSelector
      nodeId="email"
      value="goac-connected"
      onChange={onChange}
      requiredScopes={[driveScope]}
      ariaLabel="Gmail account"
      showEmail
      additionalAccounts={{ options, onSelect }}
    />,
  );
  expect(mocks.useGoogleOAuthCredentials).toHaveBeenCalledWith({
    includeEmail: true,
  });
  fireEvent.click(screen.getByRole("combobox", { name: "Gmail account" }));
  expect(screen.getByRole("listbox").hasAttribute("data-private")).toBe(true);
  expect(screen.getByRole("listbox").textContent).not.toMatch(/nango/i);
  expect(
    screen.getByRole("option", {
      name: "Primary Drive (SYNTHETIC_EMAIL_LABEL)",
    }),
  ).toBeTruthy();
  fireEvent.click(screen.getByText("Gmail account · connected yesterday"));
  expect(onSelect).toHaveBeenCalledExactlyOnceWith("nc_synthetic");
  expect(onChange).not.toHaveBeenCalled();
  rerender(
    <GoogleOAuthCredentialSelector
      nodeId="email"
      value=""
      onChange={onChange}
      requiredScopes={[driveScope]}
      ariaLabel="Gmail account"
      showEmail
      additionalAccounts={{ options, selectedId: "nc_synthetic", onSelect }}
    />,
  );
  expect(onChange).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("combobox", { name: "Gmail account" }));
  fireEvent.click(
    screen.getByRole("option", {
      name: "Primary Drive (SYNTHETIC_EMAIL_LABEL)",
    }),
  );
  expect(onChange).toHaveBeenCalledExactlyOnceWith("goac-connected");
});

test("can switch a connected Gmail account to a native template without autofilling", () => {
  const onChange = vi.fn();
  function Picker() {
    const [value, setValue] = useState("");
    const [connected, setConnected] = useState(true);
    return (
      <ReactFlowProvider>
        <WorkflowScopeContext.Provider
          value={{ workflowId: "workflow-test", readOnly: false }}
        >
          <GoogleOAuthCredentialSelector
            nodeId="email"
            value={value}
            onChange={(id) => {
              onChange(id);
              setValue(id);
              setConnected(false);
            }}
            requiredScopes={[driveScope]}
            ariaLabel="Gmail account"
            showEmail
            additionalAccounts={{
              options: [
                {
                  id: "nc_synthetic",
                  label: "Gmail account · connected yesterday",
                },
              ],
              selectedId: connected ? "nc_synthetic" : undefined,
              onSelect: () => setConnected(true),
            }}
          />
        </WorkflowScopeContext.Provider>
      </ReactFlowProvider>
    );
  }
  render(<Picker />);
  fireEvent.click(screen.getByRole("combobox", { name: "Gmail account" }));
  fireEvent.click(screen.getByText("Use template expression"));
  expect(screen.getByRole("textbox", { name: "Gmail account" })).toBeTruthy();
  expect(onChange).toHaveBeenCalledExactlyOnceWith("");
});
