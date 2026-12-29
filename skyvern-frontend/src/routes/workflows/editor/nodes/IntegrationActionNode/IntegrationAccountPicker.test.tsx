// @vitest-environment jsdom

import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { useState } from "react";
import { describe, expect, test, vi } from "vitest";
import { FeatureFlagContext } from "@/hooks/useFeatureFlag";
import { ActiveOrgContext } from "@/store/ActiveOrgContext";
import { useWorkflowHasChangesStore } from "@/store/WorkflowHasChangesStore";
import { useWorkflowYamlEditorStore } from "@/store/WorkflowYamlEditorStore";
import { useToast } from "@/components/ui/use-toast";

const organizeState = vi.hoisted(() => ({ enabled: true, fit: "no" }));

Element.prototype.scrollIntoView = () => {};

const googleQuery = vi.hoisted(() => ({
  scopeProfile: undefined as string | undefined,
  isFetching: false,
  scopes: [] as string[],
  extra: [] as Array<{
    id: string;
    action_fit?: Record<string, string>;
    scopes_granted?: string[];
  }>,
}));

vi.mock("@/hooks/useOAuthConnections", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  useOAuthConnections: () => ({
    connections: [],
    isLoading: false,
    isFetching: false,
    error: null,
  }),
}));
vi.mock("@tanstack/react-query", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@tanstack/react-query")>();
  const queryClient = new actual.QueryClient();
  return { ...actual, useQueryClient: () => queryClient };
});

const microsoftFixture = vi.hoisted(() => ({
  credentials: [] as Array<{
    id: string;
    state: string;
    credential_name: string;
    scopes_granted: string[];
    scopes_requested?: string[];
    action_fit?: Record<string, "yes" | "no" | "unknown">;
  }>,
  request: undefined as
    | { credential_id?: string; scope_profile?: string }
    | undefined,
  identityUnavailable: undefined as string | undefined,
}));
vi.mock("@/api/AxiosClient", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  getClient: async () => ({
    get: async () => ({ data: { credentials: microsoftFixture.credentials } }),
  }),
}));
vi.mock("@/components/WorkflowBlockInputTextarea", () => ({
  WorkflowBlockInputTextarea: ({
    value,
    onChange,
  }: {
    value: string;
    onChange: (value: string) => void;
  }) => (
    <textarea
      aria-label="connection id"
      value={value}
      onChange={(event) => onChange(event.target.value)}
    />
  ),
}));
vi.mock("@/hooks/useIntegrationCatalogQuery", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  useIntegrationAppNames: () => [],
}));
vi.mock("@/hooks/useGoogleOAuthCredentials", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  useGoogleOAuthCredentials: () => ({
    credentials: [
      {
        id: "goc_1",
        state: "active",
        credential_name: "Work",
        scopes_granted: googleQuery.scopes,
        gmail_organize_available: organizeState.enabled,
        action_fit: {
          "gmail.send_email": "no",
          "gmail.archive_email": organizeState.fit,
        },
      },
      ...googleQuery.extra.map((account) => ({
        state: "active",
        credential_name: account.id,
        scopes_granted: [],
        ...account,
      })),
    ],
    isLoading: false,
    isFetching: googleQuery.isFetching,
    error: null,
    startAuthorize: async (request: { scope_profile?: string }) => {
      googleQuery.scopeProfile = request.scope_profile;
      return {
        state: "test-state",
        credential_id: "goc_2",
        authorize_url: "https://example.test/authorize?state=test-state",
      };
    },
  }),
}));
vi.mock("@/hooks/useMicrosoftOAuthCredentials", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  useMicrosoftOAuthCredentials: () => ({
    credentials: microsoftFixture.credentials,
    isLoading: false,
    error: null,
    startAuthorize: async (request: {
      credential_id?: string;
      scope_profile?: string;
    }) => {
      microsoftFixture.request = request;
      if (
        request.credential_id &&
        request.credential_id === microsoftFixture.identityUnavailable
      ) {
        throw {
          response: {
            status: 409,
            data: {
              detail:
                "This Microsoft connection has no recorded account identity. Create a new connection instead.",
            },
          },
        };
      }
      return {
        state: "microsoft-state",
        authorize_url: "https://example.test/authorize?state=microsoft-state",
      };
    },
  }),
}));

import {
  IntegrationAccountPicker,
  OAuthAccountPicker,
} from "./IntegrationAccountPicker";
import { broadcastGooglePopupResult } from "@/hooks/useGoogleConnectInPlace";
import { broadcastMicrosoftPopupResult } from "@/hooks/useMicrosoftConnectInPlace";
import type { IntegrationCatalogEntryWithActions } from "./types";

const OUTLOOK_ENTRY: IntegrationCatalogEntryWithActions = {
  id: "outlook",
  name: "Outlook",
  status: "live",
  oauthProvider: "microsoft",
  oauthScopeProfile: "outlook_mail",
  requiredScopes: ["Mail.Read"],
};
const ONEDRIVE_ENTRY: IntegrationCatalogEntryWithActions = {
  ...OUTLOOK_ENTRY,
  id: "onedrive",
  name: "OneDrive and SharePoint",
  oauthScopeProfile: "onedrive_files",
  requiredScopes: ["Files.ReadWrite.All"],
};
// No shared file names this product.
const TODO_ENTRY: IntegrationCatalogEntryWithActions = {
  ...OUTLOOK_ENTRY,
  id: "microsoft_todo",
  name: "Microsoft To Do",
  oauthScopeProfile: "todo_tasks",
  requiredScopes: ["Tasks.ReadWrite"],
};

describe("integration account picker", () => {
  test("uses server fit and reconnects accounts in place", async () => {
    const native = render(
      <IntegrationAccountPicker
        nodeId="n1"
        entry={{
          id: "gmail",
          name: "Gmail",
          status: "live",
          oauthProvider: "google",
        }}
        actionKey="gmail.send_email"
        value="goc_1"
        onChange={() => {}}
      />,
    );
    expect(
      screen.getByText(
        "Missing permission for this action. Reconnect it on Integrations.",
      ),
    ).toBeTruthy();
    native.unmount();
    const organize = render(
      <IntegrationAccountPicker
        nodeId="n1"
        entry={{
          id: "gmail",
          name: "Gmail",
          status: "live",
          oauthProvider: "google",
        }}
        actionKey="gmail.archive_email"
        value="goc_1"
        onChange={() => {}}
      />,
    );
    expect(
      screen.getByText(
        "Reconnect this Gmail account and allow email organization on Integrations.",
      ),
    ).toBeTruthy();
    organize.unmount();
    organizeState.enabled = false;
    organizeState.fit = "yes";
    const settingOff = render(
      <IntegrationAccountPicker
        nodeId="n1"
        entry={{
          id: "gmail",
          name: "Gmail",
          status: "live",
          oauthProvider: "google",
        }}
        actionKey="gmail.archive_email"
        value="goc_1"
        onChange={() => {}}
      />,
    );
    expect(
      screen.getByText(
        "Gmail organization is unavailable for Google accounts.",
      ),
    ).toBeTruthy();
    fireEvent.click(screen.getByRole("combobox", { name: "Gmail account" }));
    expect(
      screen
        .getByRole("option", { name: /Work/ })
        .getAttribute("data-disabled"),
    ).not.toBeNull();
    settingOff.unmount();
    organizeState.enabled = true;
    const settingOn = render(
      <IntegrationAccountPicker
        nodeId="n1"
        entry={{
          id: "gmail",
          name: "Gmail",
          status: "live",
          oauthProvider: "google",
        }}
        actionKey="gmail.archive_email"
        value="goc_1"
        onChange={() => {}}
      />,
    );
    expect(
      screen.queryByText(
        "Gmail organization is unavailable for Google accounts.",
      ),
    ).toBeNull();
    fireEvent.click(screen.getByRole("combobox", { name: "Gmail account" }));
    expect(
      screen
        .getByRole("option", { name: /Work/ })
        .getAttribute("data-disabled"),
    ).toBeNull();
    settingOn.unmount();
    organizeState.fit = "no";

    googleQuery.isFetching = true;
    const legacyMissing = render(
      <IntegrationAccountPicker
        nodeId="n1"
        entry={{
          id: "gmail",
          name: "Gmail",
          status: "live",
          oauthProvider: "google",
        }}
        actionKey="gmail.send_email"
        value="missing"
        onChange={() => {}}
      />,
    );
    expect(
      screen.getByText(
        "Saved account is no longer connected. Pick another below.",
      ),
    ).toBeTruthy();
    legacyMissing.unmount();
    googleQuery.isFetching = false;

    const switched = render(
      <FeatureFlagContext.Provider value={() => true}>
        <IntegrationAccountPicker
          nodeId="n1"
          entry={{
            id: "gmail",
            name: "Gmail",
            status: "live",
            oauthProvider: "google",
            actions: [
              {
                id: "send_email",
                name: "Send email",
                description: "",
                inputs: {},
              },
            ],
          }}
          actionKey="gmail.send_email"
          value="goc_1"
          onChange={() => {}}
        />
      </FeatureFlagContext.Provider>,
    );
    expect(
      screen.getByRole("combobox", {
        name: "Gmail account: Missing permission to send email",
      }),
    ).toBeTruthy();
    expect(
      screen.queryByText(
        "Missing permission for this action. Reconnect it on Integrations.",
      ),
    ).toBeNull();
    fireEvent.click(
      screen.getByRole("combobox", {
        name: "Gmail account: Missing permission to send email",
      }),
    );
    expect(screen.getByText("Missing permission to send email")).toBeTruthy();
    expect(screen.getByText("Reconnect")).toBeTruthy();
    switched.unmount();

    let selection = "";
    googleQuery.extra = [
      { id: "Available", action_fit: { "gmail.send_email": "yes" } },
      { id: "Unverified", action_fit: { "gmail.send_email": "unknown" } },
    ];
    const unselected = render(
      <FeatureFlagContext.Provider value={() => true}>
        <OAuthAccountPicker
          nodeId="n1"
          entry={{
            id: "gmail",
            name: "Gmail",
            status: "live",
            oauthProvider: "google",
          }}
          actionKey="gmail.send_email"
          value=""
          onChange={(id) => {
            selection = id;
          }}
        />
      </FeatureFlagContext.Provider>,
    );
    const emptyField = screen.getByRole("combobox", { name: "Gmail account" });
    expect(emptyField.textContent).toContain("Select a Gmail account");
    expect(selection).toBe("");
    fireEvent.click(emptyField);
    expect(screen.getByText("Missing permission for this action")).toBeTruthy();
    expect(screen.getByText("Available")).toBeTruthy();
    expect(screen.getByText("Permissions unknown")).toBeTruthy();
    fireEvent.click(screen.getByText("Unverified"));
    expect(selection).toBe("Unverified");
    unselected.unmount();

    const selectedUnknown = render(
      <FeatureFlagContext.Provider value={() => true}>
        <OAuthAccountPicker
          nodeId="n1"
          entry={{
            id: "gmail",
            name: "Gmail",
            status: "live",
            oauthProvider: "google",
          }}
          actionKey="gmail.send_email"
          value="Unverified"
          onChange={() => {}}
        />
      </FeatureFlagContext.Provider>,
    );
    expect(
      screen.getByRole("combobox", {
        name: "Gmail account: Permissions unknown",
      }),
    ).toBeTruthy();
    expect(
      screen.getByRole("img", { name: "Permissions unknown" }),
    ).toBeTruthy();
    selectedUnknown.unmount();
    googleQuery.extra = [];

    function TriggerPicker() {
      const [value, setValue] = useState("");
      return (
        <FeatureFlagContext.Provider value={() => true}>
          <IntegrationAccountPicker
            nodeId="trigger-settings"
            entry={{
              id: "gmail",
              name: "Gmail",
              status: "live",
              oauthProvider: "google",
            }}
            actionKey="gmail.new_email"
            value={value}
            onChange={setValue}
            triggerNeeds={["https://www.googleapis.com/auth/gmail.readonly"]}
          />
          <output>{value || "No selection"}</output>
        </FeatureFlagContext.Provider>
      );
    }
    const trigger = render(<TriggerPicker />);
    expect(screen.getByText("No selection")).toBeTruthy();
    expect(
      screen.getByRole("combobox", { name: "Gmail account" }).textContent,
    ).toContain("Select a Gmail account");
    fireEvent.click(screen.getByRole("combobox", { name: "Gmail account" }));
    expect(
      screen.getByText("Missing permission for this trigger"),
    ).toBeTruthy();
    trigger.unmount();

    googleQuery.extra = [
      {
        id: "usable",
        scopes_granted: ["https://www.googleapis.com/auth/gmail.modify"],
      },
    ];
    googleQuery.isFetching = true;
    const refetching = render(<TriggerPicker />);
    expect(screen.getByText("No selection")).toBeTruthy();
    act(() => useWorkflowYamlEditorStore.setState({ commitInProgress: true }));
    googleQuery.isFetching = false;
    refetching.rerender(<TriggerPicker />);
    expect(screen.getByText("No selection")).toBeTruthy();
    act(() => useWorkflowYamlEditorStore.setState({ commitInProgress: false }));
    await waitFor(() =>
      expect(screen.getByText("usable", { selector: "output" })).toBeTruthy(),
    );
    refetching.unmount();

    googleQuery.extra = [];

    const channels = new Set<TestChannel>();
    class TestChannel {
      onmessage: ((event: MessageEvent<unknown>) => void) | null = null;
      constructor() {
        channels.add(this);
      }
      postMessage(data: unknown) {
        for (const channel of channels) {
          if (channel !== this)
            channel.onmessage?.({ data } as MessageEvent<unknown>);
        }
      }
      close() {
        channels.delete(this);
      }
    }
    vi.stubGlobal("BroadcastChannel", TestChannel);
    let popupUrl = "";
    const popup = {
      closed: false,
      sessionStorage: window.sessionStorage,
      location: {
        assign: (url: string) => {
          popupUrl = url;
        },
      },
      close: () => {},
      opener: null,
    };
    vi.spyOn(window, "open").mockReturnValue(popup as unknown as Window);
    function ControlledPicker() {
      const [value, setValue] = useState("goc_1");
      const [org, setOrg] = useState("org-a");
      const [nodeId, setNodeId] = useState("n1");
      return (
        <ActiveOrgContext.Provider value={org}>
          <FeatureFlagContext.Provider value={() => true}>
            <IntegrationAccountPicker
              nodeId={nodeId}
              entry={{
                id: "gmail",
                name: "Gmail",
                status: "live",
                oauthProvider: "google",
              }}
              actionKey="gmail.send_email"
              value={value}
              onChange={setValue}
            />
            <output>{value}</output>
            <button type="button" onClick={() => setOrg("org-b")}>
              Switch workspace
            </button>
            <button type="button" onClick={() => setValue("goc_manual")}>
              Switch account
            </button>
            <button type="button" onClick={() => setNodeId("n2")}>
              Switch node
            </button>
          </FeatureFlagContext.Provider>
        </ActiveOrgContext.Provider>
      );
    }
    const connecting = render(<ControlledPicker />);
    fireEvent.click(screen.getByRole("combobox", { name: /Gmail account/ }));
    fireEvent.click(screen.getByText("Connect a Gmail account"));
    await waitFor(() =>
      expect(
        popup.sessionStorage.getItem(
          "skyvern:google-oauth-integration:test-state",
        ),
      ).toBe("gmail"),
    );
    expect(new URL(popupUrl).searchParams.get("state")).toBe(
      "test-state.skyvern-popup",
    );
    await act(async () => broadcastGooglePopupResult("wrong-state", "goc_2"));
    expect(screen.getByText("goc_1")).toBeTruthy();
    await act(async () =>
      broadcastGooglePopupResult("test-state", "goc_other"),
    );
    expect(screen.getByText("goc_1")).toBeTruthy();
    googleQuery.isFetching = true;
    connecting.rerender(<ControlledPicker />);
    await act(async () => broadcastGooglePopupResult("test-state", "goc_2"));
    await waitFor(() => expect(screen.getByText("goc_2")).toBeTruthy());
    expect(
      screen.queryByText(
        "Saved account is no longer connected. Pick another below.",
      ),
    ).toBeNull();
    googleQuery.isFetching = false;
    connecting.rerender(<ControlledPicker />);
    expect(
      screen.getByText(
        "Saved account is no longer connected. Pick another below.",
      ),
    ).toBeTruthy();
    connecting.unmount();
    popup.sessionStorage.removeItem(
      "skyvern:google-oauth-integration:test-state",
    );
    const locked = render(<ControlledPicker />);
    fireEvent.click(screen.getByRole("combobox", { name: /Gmail account/ }));
    fireEvent.click(screen.getByText("Connect a Gmail account"));
    await waitFor(() =>
      expect(
        popup.sessionStorage.getItem(
          "skyvern:google-oauth-integration:test-state",
        ),
      ).toBe("gmail"),
    );
    act(() => useWorkflowYamlEditorStore.setState({ commitInProgress: true }));
    await act(async () => broadcastGooglePopupResult("test-state", "goc_2"));
    expect(screen.getByText("goc_1")).toBeTruthy();
    act(() => useWorkflowYamlEditorStore.setState({ commitInProgress: false }));
    await waitFor(() => expect(screen.getByText("goc_2")).toBeTruthy());
    locked.unmount();

    for (const [button, expected] of [
      ["Switch workspace", "goc_1"],
      ["Switch account", "goc_manual"],
    ] as const) {
      popup.sessionStorage.removeItem(
        "skyvern:google-oauth-integration:test-state",
      );
      const stale = render(<ControlledPicker />);
      fireEvent.click(screen.getByRole("combobox", { name: /Gmail account/ }));
      fireEvent.click(screen.getByText("Connect a Gmail account"));
      await waitFor(() =>
        expect(
          popup.sessionStorage.getItem(
            "skyvern:google-oauth-integration:test-state",
          ),
        ).toBe("gmail"),
      );
      act(() =>
        useWorkflowYamlEditorStore.setState({ commitInProgress: true }),
      );
      await act(async () => broadcastGooglePopupResult("test-state", "goc_2"));
      fireEvent.click(screen.getByText(button));
      act(() =>
        useWorkflowYamlEditorStore.setState({ commitInProgress: false }),
      );
      expect(screen.getByText(expected)).toBeTruthy();
      expect(screen.queryByText("goc_2")).toBeNull();
      stale.unmount();
    }

    popup.sessionStorage.removeItem(
      "skyvern:google-oauth-integration:test-state",
    );
    const switchedOrg = render(<ControlledPicker />);
    fireEvent.click(screen.getByRole("combobox", { name: /Gmail account/ }));
    fireEvent.click(screen.getByText("Connect a Gmail account"));
    await waitFor(() =>
      expect(
        popup.sessionStorage.getItem(
          "skyvern:google-oauth-integration:test-state",
        ),
      ).toBe("gmail"),
    );
    fireEvent.click(screen.getByText("Switch workspace"));
    await act(async () => broadcastGooglePopupResult("test-state", "goc_2"));
    expect(screen.getByText("goc_1")).toBeTruthy();
    switchedOrg.unmount();

    popup.sessionStorage.removeItem(
      "skyvern:google-oauth-integration:test-state",
    );
    const switchedNode = render(<ControlledPicker />);
    fireEvent.click(screen.getByRole("combobox", { name: /Gmail account/ }));
    fireEvent.click(screen.getByText("Connect a Gmail account"));
    await waitFor(() =>
      expect(
        popup.sessionStorage.getItem(
          "skyvern:google-oauth-integration:test-state",
        ),
      ).toBe("gmail"),
    );
    fireEvent.click(screen.getByText("Switch node"));
    await act(async () => broadcastGooglePopupResult("test-state", "goc_2"));
    expect(screen.getByText("goc_1")).toBeTruthy();
    expect(screen.queryByText("goc_2")).toBeNull();
    switchedNode.unmount();
    const calendar = render(
      <FeatureFlagContext.Provider value={() => true}>
        <IntegrationAccountPicker
          nodeId="n1"
          entry={{
            id: "google_calendar",
            name: "Google Calendar",
            status: "live",
            oauthProvider: "google",
            oauthScopeProfile: "google_calendar",
          }}
          actionKey="google_calendar.find_events"
          value=""
          onChange={() => {}}
        />
      </FeatureFlagContext.Provider>,
    );
    fireEvent.click(
      screen.getByRole("combobox", { name: /Google Calendar account/ }),
    );
    fireEvent.click(screen.getByText("Connect a Google Calendar account"));
    await waitFor(() =>
      expect(googleQuery.scopeProfile).toBe("google_calendar"),
    );
    calendar.unmount();
    microsoftFixture.credentials = [
      {
        id: "moc_1",
        state: "error",
        credential_name: "Outlook",
        scopes_granted: ["Mail.Read"],
        action_fit: { "outlook.read_inbox": "yes" },
      },
    ];
    function OutlookPicker({ enabled }: { enabled: boolean }) {
      const [value, setValue] = useState("moc_1");
      return (
        <FeatureFlagContext.Provider value={() => enabled}>
          <IntegrationAccountPicker
            nodeId="n1"
            entry={OUTLOOK_ENTRY}
            actionKey="outlook.read_inbox"
            value={value}
            onChange={setValue}
          />
          <output>{value}</output>
        </FeatureFlagContext.Provider>
      );
    }
    const outlookOff = render(<OutlookPicker enabled={false} />);
    fireEvent.click(screen.getByRole("combobox", { name: "Outlook account" }));
    expect(screen.getByText("Connect another account")).toBeTruthy();
    outlookOff.unmount();
    const outlook = render(<OutlookPicker enabled />);
    fireEvent.click(screen.getByRole("combobox", { name: /Outlook account/ }));
    fireEvent.click(screen.getByText("Reconnect"));
    await waitFor(() =>
      expect(microsoftFixture.request?.credential_id).toBe("moc_1"),
    );
    expect(microsoftFixture.request?.scope_profile).toBe("outlook_mail");
    expect(new URL(popupUrl).searchParams.get("state")).toBe(
      "microsoft-state.skyvern-popup",
    );
    broadcastMicrosoftPopupResult("wrong-state", "moc_1");
    broadcastMicrosoftPopupResult("microsoft-state", "moc_2");
    expect(screen.getByText("moc_1")).toBeTruthy();
    microsoftFixture.credentials = [
      {
        id: "moc_1",
        state: "active",
        credential_name: "Outlook",
        scopes_granted: ["Mail.Read"],
        action_fit: { "outlook.read_inbox": "yes" },
      },
    ];
    broadcastMicrosoftPopupResult("microsoft-state", "moc_1");
    await waitFor(() => expect(screen.getByText("moc_1")).toBeTruthy());
    fireEvent.click(screen.getByRole("combobox", { name: /Outlook account/ }));
    fireEvent.click(screen.getByText("Connect an Outlook account"));
    await waitFor(() =>
      expect(microsoftFixture.request?.credential_id).toBeUndefined(),
    );
    expect(microsoftFixture.request?.scope_profile).toBe("outlook_mail");
    microsoftFixture.credentials = [
      {
        id: "moc_2",
        state: "active",
        credential_name: "Second",
        scopes_granted: ["Mail.Read"],
        action_fit: { "outlook.read_inbox": "yes" },
      },
    ];
    broadcastMicrosoftPopupResult("microsoft-state", "moc_2");
    await waitFor(() => expect(screen.getByText("moc_2")).toBeTruthy());
    expect(
      screen.getByRole("combobox", { name: "Outlook account" }),
    ).toBeTruthy();
    outlook.unmount();
    function ToastProbe() {
      const { toasts } = useToast();
      return <>{toasts.map((item) => item.title)}</>;
    }
    const failedOutlook = render(
      <>
        <OutlookPicker enabled />
        <ToastProbe />
      </>,
    );
    popupUrl = "";
    fireEvent.click(screen.getByRole("combobox", { name: /Outlook account/ }));
    fireEvent.click(screen.getByText("Connect an Outlook account"));
    await waitFor(() =>
      expect(popupUrl).toContain("microsoft-state.skyvern-popup"),
    );
    popup.closed = true;
    expect(
      await screen.findByText(
        "Microsoft sign-in was not completed",
        {},
        { timeout: 2500 },
      ),
    ).toBeTruthy();
    popup.closed = false;
    failedOutlook.unmount();

    microsoftFixture.credentials = [
      {
        id: "moc_powerbi_requested",
        state: "error",
        credential_name: "Power BI requested",
        scopes_requested: [
          "https://analysis.windows.net/powerbi/api/Dataset.Read.All",
        ],
        scopes_granted: [],
        action_fit: { "outlook.read_inbox": "no" },
      },
      {
        id: "moc_powerbi_granted",
        state: "active",
        credential_name: "Power BI granted",
        scopes_requested: ["Dataset.Read.All"],
        scopes_granted: ["Dataset.Read.All", "Mail.Read"],
        action_fit: { "outlook.read_inbox": "no" },
      },
      {
        id: "moc_files",
        state: "active",
        credential_name: "Files account",
        scopes_requested: ["Files.ReadWrite.All"],
        scopes_granted: ["Files.ReadWrite.All"],
        action_fit: { "outlook.read_inbox": "no" },
      },
      {
        id: "moc_mail_also_granted_files",
        state: "active",
        credential_name: "Mailbox also granted files",
        scopes_requested: ["Mail.Read"],
        scopes_granted: ["Mail.Read", "Files.ReadWrite.All"],
        action_fit: { "outlook.read_inbox": "yes" },
      },
      {
        id: "moc_no",
        state: "active",
        credential_name: "No fit",
        scopes_granted: ["User.Read"],
        action_fit: { "outlook.read_inbox": "no" },
      },
      {
        id: "moc_unknown",
        state: "active",
        credential_name: "Unknown fit",
        scopes_granted: [],
        action_fit: { "outlook.read_inbox": "unknown" },
      },
      {
        id: "moc_yes",
        state: "active",
        credential_name: "Yes fit",
        scopes_granted: ["Mail.Read"],
        action_fit: { "outlook.read_inbox": "yes" },
      },
    ];
    function OutlookFitPicker({
      enabled,
      send = false,
    }: {
      enabled: boolean;
      send?: boolean;
    }) {
      const [value, setValue] = useState("");
      return (
        <FeatureFlagContext.Provider value={() => enabled}>
          <IntegrationAccountPicker
            nodeId="n1"
            entry={OUTLOOK_ENTRY}
            actionKey={send ? "outlook.send_email" : "outlook.read_inbox"}
            value={value}
            onChange={setValue}
          />
          <output data-testid="outlook-fit-value">{value}</output>
        </FeatureFlagContext.Provider>
      );
    }
    const fitOff = render(<OutlookFitPicker enabled={false} />);
    fireEvent.click(screen.getByRole("combobox", { name: "Outlook account" }));
    expect(screen.queryByText("Power BI requested")).toBeNull();
    expect(screen.queryByText("Power BI granted")).toBeNull();
    fireEvent.click(screen.getByText("No fit"));
    expect(screen.getByTestId("outlook-fit-value").textContent).toBe("moc_no");
    fitOff.unmount();

    const fitOn = render(<OutlookFitPicker enabled />);
    fireEvent.click(screen.getByRole("combobox", { name: "Outlook account" }));
    expect(screen.queryByText("Power BI requested")).toBeNull();
    expect(screen.queryByText("Power BI granted")).toBeNull();
    expect(screen.queryByText("Files account")).toBeNull();
    expect(screen.getByText("Mailbox also granted files")).toBeTruthy();
    fireEvent.click(screen.getByText("No fit"));
    expect(screen.getByTestId("outlook-fit-value").textContent).toBe("");
    await waitFor(() =>
      expect(microsoftFixture.request?.credential_id).toBe("moc_no"),
    );
    fireEvent.click(screen.getByRole("combobox", { name: "Outlook account" }));
    fireEvent.click(screen.getByText("Unknown fit"));
    expect(screen.getByTestId("outlook-fit-value").textContent).toBe(
      "moc_unknown",
    );
    fireEvent.click(screen.getByRole("combobox", { name: /Outlook account/ }));
    fireEvent.click(screen.getByText("Yes fit"));
    expect(screen.getByTestId("outlook-fit-value").textContent).toBe("moc_yes");
    fitOn.unmount();

    microsoftFixture.credentials = [
      {
        id: "own",
        state: "active",
        credential_name: "My account",
        scopes_granted: ["Mail.Send"],
        action_fit: { "outlook.send_email": "yes" },
      },
      {
        id: "other",
        state: "active",
        credential_name: "Shared account",
        scopes_granted: ["Mail.Send"],
        action_fit: { "outlook.send_email": "yes" },
      },
      {
        id: "legacy",
        state: "error",
        credential_name: "Legacy account",
        scopes_granted: ["Mail.Send"],
      },
    ];
    microsoftFixture.identityUnavailable = "legacy";
    const sendOn = render(<OutlookFitPicker enabled send />);
    fireEvent.click(screen.getByRole("combobox", { name: "Outlook account" }));
    expect(screen.getByText("Shared account")).toBeTruthy();
    expect(screen.getByText("Legacy account")).toBeTruthy();
    expect(screen.getByText("Reconnect")).toBeTruthy();
    fireEvent.click(screen.getByText("Reconnect"));
    await waitFor(() =>
      expect(microsoftFixture.request?.credential_id).toBe("legacy"),
    );
    expect(microsoftFixture.request?.scope_profile).toBe("outlook_mail_send");
    fireEvent.click(screen.getByRole("combobox", { name: "Outlook account" }));
    expect(
      await screen.findByText("Account identity unavailable"),
    ).toBeTruthy();
    fireEvent.click(screen.getByText("Connect a new account"));
    await waitFor(() =>
      expect(microsoftFixture.request?.credential_id).toBeUndefined(),
    );
    expect(microsoftFixture.request?.scope_profile).toBe("outlook_mail_send");
    fireEvent.click(screen.getByRole("combobox", { name: "Outlook account" }));
    fireEvent.click(screen.getByText("My account"));
    expect(screen.getByTestId("outlook-fit-value").textContent).toBe("own");
    sendOn.unmount();
    microsoftFixture.identityUnavailable = undefined;

    const products = [
      { entry: OUTLOOK_ENTRY, account: "Mail account" },
      { entry: ONEDRIVE_ENTRY, account: "Files account" },
      { entry: TODO_ENTRY, account: "Tasks account" },
    ];
    const accountOf = ({ entry, account }: (typeof products)[number]) => ({
      id: `moc_${entry.id}`,
      state: "active",
      credential_name: account,
      scopes_requested: entry.requiredScopes,
      scopes_granted: entry.requiredScopes ?? [],
    });
    function ProductPicker({
      entry,
    }: {
      entry: IntegrationCatalogEntryWithActions;
    }) {
      const [value, setValue] = useState("");
      // The editor draws every step again on each change to this store.
      useWorkflowHasChangesStore();
      return (
        <FeatureFlagContext.Provider value={() => true}>
          <IntegrationAccountPicker
            nodeId="n1"
            entry={entry}
            actionKey={`${entry.id}.any_action`}
            value={value}
            onChange={(id) => setValue(id)}
          />
          <output data-testid="picked">{value}</output>
        </FeatureFlagContext.Provider>
      );
    }
    microsoftFixture.credentials = products.map(accountOf);
    for (const { entry, account } of products) {
      const picker = render(<ProductPicker entry={entry} />);
      fireEvent.click(screen.getByRole("combobox"));
      expect(
        products.filter((item) => screen.queryByText(item.account)),
      ).toEqual([{ entry, account }]);
      picker.unmount();
    }

    microsoftFixture.credentials = [];
    const todo = render(<ProductPicker entry={TODO_ENTRY} />);
    popupUrl = "";
    fireEvent.click(screen.getByRole("combobox"));
    fireEvent.click(screen.getByText("Connect a Microsoft To Do account"));
    await waitFor(() => expect(popupUrl).toContain("microsoft-state"));
    expect(microsoftFixture.request?.scope_profile).toBe("todo_tasks");
    microsoftFixture.credentials = products.map(accountOf);
    broadcastMicrosoftPopupResult("microsoft-state", "moc_microsoft_todo");
    await waitFor(() =>
      expect(screen.getByTestId("picked").textContent).toBe(
        "moc_microsoft_todo",
      ),
    );
    todo.unmount();
    microsoftFixture.credentials = [];
    vi.restoreAllMocks();
    vi.unstubAllGlobals();

    const entry: IntegrationCatalogEntryWithActions = {
      id: "google_drive",
      name: "Google Drive",
      status: "live" as const,
      oauthProvider: "google" as const,
      actions: [
        {
          id: "list_folder",
          name: "List folder",
          description: "List folder",
          inputs: {},
          acts: false,
          runsVia: "runner:google_drive_folder",
        },
        {
          id: "create_folder",
          name: "Create folder",
          description: "Create folder",
          inputs: {},
          acts: true,
          runsVia: "runner:google_drive_folder",
        },
      ],
    };
    googleQuery.scopes = [
      "https://www.googleapis.com/auth/drive.file",
      "openid",
    ];
    const drivePicker = () => (
      <FeatureFlagContext.Provider value={() => true}>
        <IntegrationAccountPicker
          nodeId="n1"
          entry={entry}
          actionKey="google_drive.list_folder"
          value="goc_1"
          onChange={() => {}}
        />
      </FeatureFlagContext.Provider>
    );
    const narrow = render(drivePicker());
    fireEvent.click(
      screen.getByRole("combobox", { name: "Google Drive account" }),
    );
    expect(screen.getByText("Can only see files you choose")).toBeTruthy();
    googleQuery.scopes = [
      "https://www.googleapis.com/auth/drive.file",
      "https://www.googleapis.com/auth/spreadsheets",
      "openid",
    ];
    narrow.rerender(drivePicker());
    expect(screen.queryByText("Can only see files you choose")).toBeNull();
    narrow.unmount();
    googleQuery.scopes = [];
  }, 20_000);
});
