// @vitest-environment jsdom

import { act, fireEvent, render, screen } from "@testing-library/react";
import { useState, type ReactNode } from "react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { NodeProps } from "@xyflow/react";
import { FeatureFlagContext } from "@/hooks/useFeatureFlag";
import { WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG } from "@/util/featureFlags";
import { WorkflowPermanentIdContext } from "@/routes/workflows/WorkflowPermanentIdContext";
import { describe, expect, test, vi } from "vitest";

const drive = vi.hoisted(() => ({
  realEmail: false,
  refresh: null as null | (() => void),
  saved: null as null | {
    workflow_permanent_id: string;
    workflow_definition: {
      blocks: Array<{
        label: string;
        block_type: string;
        integration_id: string;
        action_id: string;
        connection_id: string | null;
        inputs: Record<string, unknown>;
      }>;
    };
  },
  node: {
    id: "drive-node",
    type: "integrationAction",
    data: {
      label: "folder",
      editable: true,
      integrationId: "google_drive",
      actionId: "create_folder",
      connectionId: "account",
      inputs: {},
      parameterKeys: [],
    },
  },
  catalog: [
    {
      id: "google_drive",
      name: "Google Drive",
      status: "live",
      oauthProvider: "google",
      actions: [
        {
          id: "create_folder",
          name: "Create folder",
          description: "",
          inputs: {
            properties: {
              folder_name: {
                type: "string",
                title: "Folder name",
                format: undefined as string | undefined,
              },
            },
            required: ["folder_name"],
          },
        },
      ],
    },
  ],
}));
vi.mock("@xyflow/react", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@xyflow/react")>()),
  useNodesData: () => drive.node,
  useNodes: () => [],
  useEdges: () => [],
  Handle: () => null,
}));
vi.mock("@/hooks/useGoogleOAuthCredentials", async (importOriginal) => ({
  ...(await importOriginal<
    typeof import("@/hooks/useGoogleOAuthCredentials")
  >()),
  useGoogleOAuthCredentials: () => ({
    isLoading: false,
    isSuccess: true,
    credentials: [
      {
        id: "account",
        connected_by_you: true,
        scopes_granted: ["https://www.googleapis.com/auth/drive.file"],
      },
    ],
  }),
}));
vi.mock("@/hooks/useGoogleDriveFiles", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/useGoogleDriveFiles")>()),
  useGoogleDriveItem: () => ({ data: undefined, isError: false }),
}));
vi.mock("@/util/googleDrivePicker", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/util/googleDrivePicker")>()),
  drivePickerConfigured: true,
  drivePickerUnavailableReason: null,
}));
vi.mock("@/hooks/useIntegrationCatalogQuery", () => ({
  useIntegrationCatalogQuery: () => ({ data: drive.catalog, isLoading: false }),
  useIntegrationAppNames: () => [],
}));
vi.mock("../../useUpdate", () => ({
  useUpdate: () => (updates: object | ((current: object) => object)) => {
    Object.assign(
      drive.node.data,
      typeof updates === "function" ? updates(drive.node.data) : updates,
    );
    drive.refresh?.();
  },
}));
vi.mock("../../collapse/CollapseContext", () => ({
  useCollapseContext: () => ({ open: true }),
}));
vi.mock("../../collapse/NodeBody", () => ({
  NodeBody: ({ children }: { children: ReactNode }) => children,
}));
vi.mock("../BuildModeOnly", () => ({
  BuildModeOnly: ({ children }: { children: ReactNode }) => children,
}));
vi.mock("../components/NodeHeader", () => ({ NodeHeader: () => null }));
vi.mock("@/routes/workflows/hooks/useWorkflowRunQuery", () => ({
  useWorkflowRunQuery: () => ({}),
}));
vi.mock("@/routes/workflows/hooks/useWorkflowQuery", () => ({
  useWorkflowQuery: () => ({ data: drive.saved }),
}));
vi.mock("./IntegrationAccountPicker", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("./IntegrationAccountPicker")>();
  return {
    ...actual,
    IntegrationAccountPicker: (
      props: React.ComponentProps<typeof actual.IntegrationAccountPicker>,
    ) => {
      const aria = useRequiredFieldAria();
      return drive.realEmail ? (
        <actual.IntegrationAccountPicker {...props} />
      ) : (
        <button {...aria}>Account</button>
      );
    },
  };
});
vi.mock("../SendEmailNode/SendEmailEditor", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("../SendEmailNode/SendEmailEditor")>();
  return {
    ...actual,
    SendEmailFields: (
      props: React.ComponentProps<typeof actual.SendEmailFields>,
    ) =>
      drive.realEmail ? (
        <actual.SendEmailFields {...props} />
      ) : (
        <>
          <p>Send fields</p>
          <button onClick={() => props.update({ cc: "cc@example.test" })}>
            Set Cc
          </button>
          <button onClick={() => props.update({ bcc: "bcc@example.test" })}>
            Set Bcc
          </button>
          <button
            onClick={() => props.update({ replyToMessageId: "message-id" })}
          >
            Set reply
          </button>
        </>
      ),
  };
});
vi.mock("../TaskNode/ParametersMultiSelect", () => ({
  ParametersMultiSelect: () => null,
}));

vi.mock("@/components/WorkflowBlockInputTextarea", () => ({
  WorkflowBlockInputTextarea: ({
    name,
    value,
    onChange,
    "aria-invalid": ariaInvalid,
    "aria-describedby": ariaDescribedBy,
    "aria-required": ariaRequired,
  }: {
    name: string;
    value: string;
    onChange: (value: string) => void;
    "aria-invalid"?: boolean;
    "aria-describedby"?: string;
    "aria-required"?: boolean;
  }) => (
    <textarea
      aria-label={name}
      aria-invalid={ariaInvalid}
      aria-describedby={ariaDescribedBy}
      aria-required={ariaRequired}
      value={value}
      onChange={(event) => onChange(event.target.value)}
    />
  ),
}));

vi.mock("@/routes/workflows/editor/hooks/useOAuthCredentialAutoFill", () => ({
  useOAuthCredentialAutoFill: () => {},
}));
vi.mock("@/hooks/useMicrosoftOAuthCredentials", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  useMicrosoftOAuthCredentials: () => ({
    credentials: drive.realEmail
      ? [
          {
            id: "moc_1",
            state: "active",
            credential_name: "First account",
            scopes_granted: ["Mail.Send"],
            action_fit: { "outlook.send_email": "yes" },
          },
          {
            id: "moc_2",
            state: "active",
            credential_name: "Second account",
            scopes_granted: ["Mail.Send"],
            action_fit: { "outlook.send_email": "yes" },
          },
        ]
      : [],
    isLoading: false,
  }),
}));

import {
  InputField,
  IntegrationActionEditor,
  IntegrationActionNode,
  StoredInboxAccount,
} from "./IntegrationActionNode";
import { emailInboxNodeDefaultData } from "../EmailInboxNode/types";
import { sendEmailNodeDefaultData } from "../SendEmailNode/types";
import { getWorkflowBlocks } from "../../workflowEditorUtils";
import type { AppNode } from "..";
import {
  integrationActionNodeDefaultData,
  type IntegrationActionSpec,
  type IntegrationActionNodeData,
  type IntegrationActionNode as IntegrationActionNodeType,
} from "./types";
import { storedEmailNodeFor } from "./emailProviderBlocks";
import {
  RequiredMark,
  RequiredWhenEmpty,
  useRequiredFieldAria,
} from "../RequiredField";
import { useRequiredAttemptStore } from "../useRequiredAttemptStore";

function Harness({ initial }: { initial: unknown }) {
  const [value, setValue] = useState<unknown>(initial);
  return (
    <>
      <InputField
        nodeId="n1"
        name="amount"
        schema={{ type: "number" }}
        value={value}
        disabled={false}
        onChange={setValue}
      />
      <output data-testid="stored">{JSON.stringify(value)}</output>
      <button onClick={() => setValue(42)}>set elsewhere</button>
    </>
  );
}

describe("integration action input fields", () => {
  test("a dropdown stays a dropdown unless its value is a template", () => {
    const field = (value: unknown) => (
      <InputField
        nodeId="n1"
        name="mode"
        schema={{ type: "string", enum: ["append", "update"] }}
        value={value}
        disabled={false}
        onChange={() => {}}
      />
    );
    const { rerender } = render(field("append"));
    expect(screen.getByRole("combobox")).toBeTruthy();

    rerender(field("{{ mode }}"));
    expect(screen.queryByRole("combobox")).toBeNull();
    expect((screen.getByLabelText("mode") as HTMLTextAreaElement).value).toBe(
      "{{ mode }}",
    );

    const originalActions = drive.catalog[0]!.actions;
    const originalConnection = drive.node.data.connectionId;
    const folder = originalActions[0]!;
    const createFolder = {
      ...folder,
      description: "Creates a folder",
      inputs: {
        ...folder.inputs,
        properties: {
          ...folder.inputs.properties,
          parent_folder_id: {
            type: "string",
            format: "google_drive_folder",
            description: "Folder help",
          },
          folder_name: {
            ...folder.inputs.properties.folder_name,
            description: "Name help",
          },
        },
      },
    };
    drive.catalog[0]!.actions = [
      {
        ...createFolder,
        id: "list_folder",
        name: "List folder",
        description: "Lists items",
      },
      createFolder,
      {
        ...createFolder,
        id: "move_file",
        name: "Move file",
        description: "Moves a file",
      },
      {
        ...createFolder,
        id: "search",
        name: "Search Drive",
        description: "Find files and folders",
      },
    ];
    drive.node.data.connectionId = "";
    const queryClient = new QueryClient();
    const editor = (enabled: boolean) => (
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>
          <WorkflowPermanentIdContext.Provider value="wpid_test">
            <FeatureFlagContext.Provider value={() => enabled}>
              <IntegrationActionEditor blockId="menu-node" />
            </FeatureFlagContext.Provider>
          </WorkflowPermanentIdContext.Provider>
        </MemoryRouter>
      </QueryClientProvider>
    );
    rerender(editor(false));
    expect(screen.getByText("Folder help")).toBeTruthy();
    expect(screen.getByText("Name help")).toBeTruthy();
    expect(screen.getByText("Parameter bindings")).toBeTruthy();
    expect(screen.queryByText("Advanced")).toBeNull();
    fireEvent.keyDown(screen.getByRole("combobox", { name: "Action" }), {
      key: "ArrowDown",
    });
    expect(screen.queryByText("Folders")).toBeNull();
    expect(screen.queryByText("Creates a folder")).toBeNull();
    expect(screen.getByText("Find")).toBeTruthy();
    expect(screen.getByText("Find files and folders")).toBeTruthy();
    fireEvent.keyDown(screen.getByRole("listbox"), { key: "Escape" });
    rerender(editor(true));
    expect(screen.queryByText("Folder help")).toBeNull();
    expect(screen.queryByText("Name help")).toBeNull();
    expect(screen.queryByText("Parameter bindings")).toBeNull();
    fireEvent.click(screen.getByText("Advanced"));
    expect(screen.getByText("Parameter bindings")).toBeTruthy();
    fireEvent.keyDown(screen.getByRole("combobox", { name: "Action" }), {
      key: "ArrowDown",
    });
    expect(screen.getByText("Folders")).toBeTruthy();
    expect(screen.getByText("Files")).toBeTruthy();
    expect(screen.getByText("Find")).toBeTruthy();
    expect(screen.getByText("Find files and folders")).toBeTruthy();
    expect(screen.getByText("Creates a folder")).toBeTruthy();
    expect(
      screen
        .getByRole("option", { name: "Create folder" })
        .getAttribute("aria-describedby"),
    ).toBe(screen.getByText("Creates a folder").id);
    drive.catalog[0]!.actions = originalActions;
    drive.node.data.connectionId = originalConnection;

    const action: IntegrationActionSpec = {
      id: "read_inbox",
      name: "Read inbox",
      description: "",
      runsVia: "block:email_inbox",
      inputs: {
        properties: {
          email_client: { const: "gmail" },
          message_id: { type: "string" },
        },
      },
    };
    function InboxHarness({
      provider = "gmail",
    }: {
      provider?: "gmail" | "outlook";
    }) {
      const providerAction = {
        ...action,
        inputs: {
          properties: {
            ...action.inputs.properties,
            email_client: { const: provider },
          },
        },
      };
      const [data, setData] = useState<IntegrationActionNodeData>({
        ...integrationActionNodeDefaultData,
        integrationId: provider,
        actionId: action.id,
        connectionId: "{{ old_account }}",
        parameterKeys: ["old_account"],
        inputs: { message_id: "old-message" },
        storedAsEmailBlock: true,
        storedEmailAction: providerAction,
        storedEmailData: {
          ...emailInboxNodeDefaultData,
          prompt: "{{ old_account }}",
        },
      });
      const stored = storedEmailNodeFor({
        id: "inbox",
        type: "integrationAction",
        position: { x: 0, y: 0 },
        data,
      });
      return (
        <>
          <StoredInboxAccount
            blockId="inbox"
            data={data}
            update={(changes) =>
              setData((current) => ({ ...current, ...changes }))
            }
          />
          <output data-testid="inbox-stored">
            {JSON.stringify(stored?.data)}
          </output>
        </>
      );
    }
    rerender(<InboxHarness />);
    const account = screen.getByLabelText(
      "credentialId:google",
    ) as HTMLTextAreaElement;
    expect(account.value).toBe("{{ old_account }}");
    expect(
      screen.queryByText(/Saved account is no longer connected/),
    ).toBeNull();
    fireEvent.change(account, { target: { value: "{{ new_account }}" } });
    expect(
      JSON.parse(screen.getByTestId("inbox-stored").textContent ?? "{}"),
    ).toMatchObject({
      credentialId: "{{ new_account }}",
      parameterKeys: ["old_account", "new_account"],
      messageId: "",
    });
    fireEvent.click(screen.getByText("Use account picker"));
    fireEvent.click(screen.getByRole("combobox", { name: "Gmail account" }));
    fireEvent.click(screen.getByText("Use template expression"));
    fireEvent.change(screen.getByLabelText("credentialId:google"), {
      target: { value: "{{ created_account }}" },
    });
    expect(
      JSON.parse(screen.getByTestId("inbox-stored").textContent ?? "{}"),
    ).toMatchObject({
      credentialId: "{{ created_account }}",
      parameterKeys: ["old_account", "created_account"],
    });

    rerender(<InboxHarness key="outlook" provider="outlook" />);
    const outlookAccount = screen.getByLabelText(
      "credentialId:microsoft",
    ) as HTMLTextAreaElement;
    expect(outlookAccount.value).toBe("{{ old_account }}");
    fireEvent.change(outlookAccount, {
      target: { value: "{{ outlook_account }}" },
    });
    expect(
      JSON.parse(screen.getByTestId("inbox-stored").textContent ?? "{}"),
    ).toMatchObject({
      credentialId: "{{ outlook_account }}",
      parameterKeys: ["old_account", "outlook_account"],
    });
  });

  test("keeps partial decimals while storing the number, and shows outside edits", () => {
    const initial = render(<Harness initial={undefined} />);
    const field = screen.getByLabelText("amount") as HTMLTextAreaElement;

    fireEvent.change(field, { target: { value: "1." } });
    expect(field.value).toBe("1.");
    fireEvent.change(field, { target: { value: "1.50" } });
    expect(field.value).toBe("1.50");
    expect(screen.getByTestId("stored").textContent).toBe("1.5");

    fireEvent.click(screen.getByText("set elsewhere"));
    expect(field.value).toBe("42");

    fireEvent.change(field, { target: { value: "{{" } });
    fireEvent.change(field, { target: { value: "{{ amount }}" } });
    expect(screen.getByLabelText("amount")).toBe(field);
    expect(field.value).toBe("{{ amount }}");
    expect(screen.getByTestId("stored").textContent).toBe('"{{ amount }}"');
    initial.unmount();

    const required = (enabled: boolean, saved = false) => (
      <>
        {enabled ? <RequiredMark /> : null}
        <RequiredWhenEmpty enabled={enabled} empty saved={saved}>
          {(aria) => <input {...aria} aria-label="Folder name" />}
        </RequiredWhenEmpty>
      </>
    );
    const view = render(required(false));
    expect(screen.queryByText("Required")).toBeNull();
    fireEvent.focus(screen.getByLabelText("Folder name"));
    fireEvent.blur(screen.getByLabelText("Folder name"));
    expect(screen.queryByText("Required")).toBeNull();
    view.unmount();

    const fresh = render(required(true));
    expect(screen.getByLabelText("required")).toBeTruthy();
    expect(screen.queryByText("Required")).toBeNull();
    fireEvent.focus(screen.getByLabelText("Folder name"));
    fireEvent.blur(screen.getByLabelText("Folder name"));
    expect(screen.getByText("Required")).toBeTruthy();
    const invalid = screen.getByLabelText("Folder name");
    expect(invalid.getAttribute("aria-invalid")).toBe("true");
    expect(
      document.getElementById(invalid.getAttribute("aria-describedby")!)
        ?.textContent,
    ).toBe("Required");
    fresh.unmount();

    const attempted = render(required(true));
    expect(screen.queryByText("Required")).toBeNull();
    act(() => useRequiredAttemptStore.getState().attempt());
    expect(screen.getByText("Required")).toBeTruthy();
    attempted.unmount();

    const saved = render(required(true, true));
    expect(screen.getByText("Required")).toBeTruthy();
    saved.unmount();

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const driveView = (enabled: boolean) => (
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>
          <WorkflowPermanentIdContext.Provider value="wpid_test">
            <FeatureFlagContext.Provider
              value={(flag) =>
                flag === WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG
                  ? enabled
                  : undefined
              }
            >
              <IntegrationActionNode
                {...(drive.node as unknown as NodeProps<IntegrationActionNodeType>)}
              />
            </FeatureFlagContext.Provider>
          </WorkflowPermanentIdContext.Provider>
        </MemoryRouter>
      </QueryClientProvider>
    );
    const off = render(driveView(false));
    expect(screen.queryByLabelText(/Not ready/)).toBeNull();
    expect(screen.queryByLabelText("required")).toBeNull();
    expect(
      screen
        .getByRole("button", { name: "Account" })
        .getAttribute("aria-required"),
    ).toBeNull();
    expect(
      screen.getByLabelText("folder_name").getAttribute("aria-required"),
    ).toBeNull();
    fireEvent.blur(screen.getByLabelText("folder_name"));
    expect(screen.queryByText("Required")).toBeNull();
    off.unmount();

    const driveOn = render(driveView(true));
    expect(screen.getByLabelText(/Not ready.*Folder name/)).toBeTruthy();
    expect(screen.getAllByLabelText("required")).toHaveLength(2);
    expect(
      screen.getByLabelText("folder_name").getAttribute("aria-required"),
    ).toBe("true");
    expect(screen.queryByText("Required")).toBeNull();
    fireEvent.focus(screen.getByLabelText("folder_name"));
    fireEvent.blur(screen.getByLabelText("folder_name"));
    expect(screen.getByText("Required")).toBeTruthy();
    const folder = screen.getByLabelText("folder_name");
    expect(folder.getAttribute("aria-invalid")).toBe("true");
    expect(
      document.getElementById(folder.getAttribute("aria-describedby")!)
        ?.textContent,
    ).toBe("Required");
    driveOn.unmount();
    const touchedReopen = render(driveView(true));
    expect(screen.getByText("Required")).toBeTruthy();
    touchedReopen.unmount();

    act(() => useRequiredAttemptStore.getState().attempt());
    const reopened = render(driveView(true));
    expect(screen.getByText("Required")).toBeTruthy();
    reopened.unmount();
    drive.node.data.actionId = "list_folder";
    drive.catalog[0]!.actions[0]!.id = "list_folder";
    const switched = render(driveView(true));
    expect(screen.queryByText("Required")).toBeNull();
    switched.unmount();
    drive.node.data.actionId = "create_folder";
    drive.catalog[0]!.actions[0]!.id = "create_folder";

    drive.saved = {
      workflow_permanent_id: "wpid_test",
      workflow_definition: {
        blocks: [
          {
            label: "folder",
            block_type: "integration_action",
            integration_id: "google_drive",
            action_id: "create_folder",
            connection_id: "account",
            inputs: {},
          },
        ],
      },
    };
    drive.node.id = "saved-drive";
    const savedDrive = render(driveView(true));
    expect(screen.getByText("Required")).toBeTruthy();
    savedDrive.unmount();
    drive.saved.workflow_definition.blocks[0]!.inputs = { folder_name: "ok" };
    drive.node.id = "saved-complete-drive";
    drive.node.data.connectionId = "";
    const clearedDrive = render(driveView(true));
    const account = screen.getByRole("button", { name: "Account" });
    expect(account.getAttribute("aria-required")).toBe("true");
    expect(screen.queryByText("Required")).toBeNull();
    fireEvent.blur(screen.getByLabelText("folder_name"));
    expect(screen.getByText("Required")).toBeTruthy();
    fireEvent.blur(account);
    expect(screen.getAllByText("Required")).toHaveLength(2);
    clearedDrive.unmount();
    drive.saved.workflow_definition.blocks[0]!.connection_id = null;
    drive.node.id = "saved-empty-account-drive";
    const savedEmptyAccount = render(driveView(true));
    expect(screen.getByText("Required")).toBeTruthy();
    savedEmptyAccount.unmount();
    drive.node.data.connectionId = "account";
    drive.node.id = "drive-node";
    drive.saved = null;
    drive.node.id = "empty-array-drive";
    drive.node.data.inputs = { folder_name: [] };
    drive.catalog[0]!.actions[0]!.inputs.properties.folder_name.type = "array";
    const emptyArray = render(driveView(true));
    expect(screen.getByLabelText(/Not ready.*Folder name/)).toBeTruthy();
    fireEvent.blur(screen.getByLabelText("folder_name"));
    expect(screen.getByText("Required")).toBeTruthy();
    emptyArray.unmount();
    drive.node.id = "picker-drive";
    drive.node.data.inputs = {};
    drive.catalog[0]!.actions[0]!.inputs.properties.folder_name.type = "string";
    drive.catalog[0]!.actions[0]!.inputs.properties.folder_name.format =
      "google_drive_folder";
    const picker = render(driveView(true));
    const pickerButton = screen.getByRole("button", {
      name: "Choose a folder in Google Drive",
    });
    expect(screen.queryByText("Required")).toBeNull();
    act(() => useRequiredAttemptStore.getState().attempt());
    expect(pickerButton.getAttribute("aria-invalid")).toBe("true");
    expect(pickerButton.getAttribute("aria-describedby")).toBe(
      screen.getByText("Required").id,
    );
    picker.unmount();
    drive.node.id = "drive-node";
    drive.catalog[0]!.actions[0]!.inputs.properties.folder_name.format =
      undefined;
    drive.node.data.integrationId = "gmail";
    drive.node.data.actionId = "send_email";
    drive.node.data.connectionId = "";
    drive.catalog[0]!.id = "gmail";
    drive.catalog[0]!.actions[0]!.id = "send_email";
    const rich = render(driveView(true));
    expect(screen.getByText("Send fields")).toBeTruthy();
    expect(screen.queryByLabelText(/Not ready/)).toBeNull();
    expect(screen.getAllByLabelText("required")).toHaveLength(1);
    expect(screen.queryByText("Required")).toBeNull();
    rich.unmount();

    for (const [button, input, value] of [
      ["Set Cc", "cc", ["cc@example.test"]],
      ["Set Bcc", "bcc", ["bcc@example.test"]],
      ["Set reply", "reply_to_message_id", "message-id"],
    ] as const) {
      drive.node.data.inputs = {};
      const on = render(driveView(true));
      fireEvent.click(screen.getByRole("button", { name: button }));
      expect(drive.node.data.inputs).toMatchObject({
        recipients: [],
        [input]: value,
      });
      on.unmount();

      drive.node.data.inputs = {};
      const off = render(driveView(false));
      fireEvent.click(screen.getByRole("button", { name: button }));
      expect(drive.node.data.inputs).not.toHaveProperty("recipients");
      expect(drive.node.data.inputs).toMatchObject({ [input]: value });
      off.unmount();
    }
    drive.node.data.inputs = { recipients: ["to@example.test"] };
    const existingRecipients = render(driveView(true));
    fireEvent.click(screen.getByRole("button", { name: "Set Cc" }));
    expect(drive.node.data.inputs).toMatchObject({
      recipients: ["to@example.test"],
      cc: ["cc@example.test"],
    });
    existingRecipients.unmount();

    // Exercise the real Outlook editor, picker and workflow serialization together.
    drive.realEmail = true;
    const outlookAction = {
      id: "send_email",
      name: "Send email",
      description: "",
      runsVia: "block:send_email",
      inputs: {
        properties: {
          transport: { const: "outlook" },
          recipients: { type: "array" },
          cc: { type: "array" },
          bcc: { type: "array" },
          subject: { type: "string" },
          body: { type: "string" },
          body_format: { type: "string" },
          file_attachments: { type: "array" },
        },
      },
    };
    Object.assign(drive.catalog[0]!, {
      id: "outlook",
      name: "Outlook",
      oauthProvider: "microsoft",
      actions: [outlookAction],
    });
    Object.assign(drive.node.data, {
      label: "outlook_send",
      integrationId: "outlook",
      actionId: "send_email",
      connectionId: "moc_1",
      inputs: {},
      storedAsEmailBlock: true,
      storedEmailAction: outlookAction,
      storedEmailData: {
        ...sendEmailNodeDefaultData,
        transport: "outlook",
        fileAttachments: "",
      },
    });
    function OutlookEditorHarness() {
      const [, setVersion] = useState(0);
      drive.refresh = () => setVersion((version) => version + 1);
      return <IntegrationActionEditor blockId={drive.node.id} />;
    }
    const outlook = render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>
          <FeatureFlagContext.Provider value={() => true}>
            <OutlookEditorHarness />
          </FeatureFlagContext.Provider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByRole("combobox", { name: "Outlook account" }));
    fireEvent.click(screen.getByText("Second account"));
    const changeInput = (name: string, value: string) => {
      const input = outlook.container.querySelector<HTMLInputElement>(
        `input[name="${name}"]`,
      );
      if (!input) throw new Error(`Missing ${name} input`);
      fireEvent.change(input, { target: { value } });
    };
    changeInput("recipients", "to@example.test");
    changeInput("subject", "Status");
    fireEvent.change(screen.getByLabelText("body"), {
      target: { value: "Ready" },
    });
    fireEvent.click(screen.getByText("Optional"));
    changeInput("cc", "cc@example.test");
    changeInput("bcc", "bcc@example.test");
    changeInput("fileAttachments", "report.pdf");
    expect(screen.queryByText(/SMTP/i)).toBeNull();
    expect(screen.queryByText(/Reply to the email/)).toBeNull();
    const savedOutlook = getWorkflowBlocks(
      [drive.node as unknown as AppNode],
      [],
    );
    expect(savedOutlook[0]).toMatchObject({
      block_type: "send_email",
      transport: "outlook",
      credential_id: "moc_2",
      recipients: ["to@example.test"],
      cc: ["cc@example.test"],
      bcc: ["bcc@example.test"],
      subject: "Status",
      body: "Ready",
      file_attachments: ["report.pdf"],
    });
    expect(savedOutlook[0]).not.toHaveProperty("reply_to_message_id");
    expect(
      Object.keys(savedOutlook[0]!).some((key) => key.includes("smtp")),
    ).toBe(false);
    outlook.unmount();
    drive.refresh = null;
    drive.realEmail = false;
  });
});
