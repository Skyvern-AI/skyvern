// @vitest-environment jsdom

import {
  QueryClient,
  QueryClientProvider,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { useState, type ReactNode, type SelectHTMLAttributes } from "react";
import {
  MemoryRouter,
  Route,
  Routes,
  createMemoryRouter,
  RouterProvider,
  Link,
  useBlocker,
} from "react-router-dom";
import type * as ReactRouterDom from "react-router-dom";
import {
  afterAll,
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  test,
  vi,
} from "vitest";
import posthog from "posthog-js";
import { AxiosError, AxiosHeaders } from "axios";

import { ProxyLocation } from "@/api/types";
import { ActiveOrgContext } from "@/store/ActiveOrgContext";
import {
  getRecoveryGuidanceRetryNavigation,
  type RecoveryGuidanceTelemetryContext,
} from "@/util/onboarding/recoveryGuidanceTelemetry";

type RunRequestPayload = {
  reuse_browser_session: boolean | null;
  [key: string]: unknown;
};

const mocks = vi.hoisted(() => ({
  navigate: vi.fn(),
  integrationEnabled: false as boolean | undefined,
  workflowFetching: false,
  workflowError: false,
  liveWorkflowQuery: false,
  readCachedWorkflow: false,
  get: vi.fn(),
  post: vi.fn<
    (
      url: string,
      body: RunRequestPayload,
    ) => Promise<{ data: { workflow_run_id: string } }>
  >(),
  workflow: {
    title: "Test workflow",
    workflow_definition: {
      blocks: [{ block_type: "navigation", label: "block_1" }] as Array<{
        block_type: string;
        label: string;
        url?: string | null;
        parameters?: Array<unknown> | null;
        integration_id?: string;
        action_id?: string;
        connection_id?: string;
        inputs?: Record<string, unknown>;
      }>,
      parameters: [],
    },
    run_with: "agent",
    ai_fallback: true,
    cache_key: "default",
    browser_profile_key: null,
  },
}));

vi.mock("posthog-js", () => ({
  default: { capture: vi.fn() },
}));

vi.mock("react-router-dom", async () => {
  const actual =
    await vi.importActual<typeof ReactRouterDom>("react-router-dom");
  return {
    ...actual,
    useNavigate: () => mocks.navigate,
  };
});

vi.mock("@/api/AxiosClient", () => ({
  getClient: async () => ({ post: mocks.post, get: mocks.get }),
}));
vi.mock("@/hooks/useCredentialGetter", () => ({
  useCredentialGetter: () => vi.fn(),
}));
vi.mock("@/hooks/useApiCredential", () => ({
  useCopyApiCredential: () => null,
}));
vi.mock("@/routes/workflows/hooks/useWorkflowQuery", () => ({
  useWorkflowQuery: () => {
    const client = useQueryClient();
    const [isError, setIsError] = useState(mocks.workflowError);
    const query = useQuery({
      queryKey: ["workflow", "wpid_test"],
      queryFn: async () => {
        const response = await mocks.get("/workflows/wpid_test");
        return response.data;
      },
      enabled: mocks.liveWorkflowQuery,
      retry: false,
    });
    if (mocks.liveWorkflowQuery) return query;
    return {
      data: mocks.readCachedWorkflow
        ? client.getQueryData(["workflow", "wpid_test"])
        : mocks.workflow,
      isFetching: mocks.workflowFetching,
      isError,
      refetch: () => setIsError(false),
    };
  },
}));
vi.mock("@/routes/workflows/hooks/useCredentialsQuery", () => ({
  useCredentialsQuery: () => ({ data: [] }),
}));
vi.mock("@/hooks/useWorkflowStudioEnabled", () => ({
  useWorkflowStudioEnabled: () => false,
}));
vi.mock("@/hooks/useFeatureFlag", () => ({
  useFeatureFlag: (flag: string) =>
    flag === "WORKFLOW_INTEGRATION_UPDATES_ENABLED"
      ? mocks.integrationEnabled
      : flag === "browser_memory_v1",
}));
vi.mock("posthog-js/react", () => ({
  useFeatureFlagVariantKey: () => undefined,
  usePostHog: () => ({ capture: vi.fn() }),
}));
vi.mock("@/hooks/usePostHogFeatureFlag", () => ({
  usePostHogFeatureFlagVariantKey: () => undefined,
}));
vi.mock("@/store/onboarding/useOnboardingState", () => ({
  useOnboardingStateOptional: () => null,
}));
vi.mock("@/components/CopyApiCommandDropdown", () => ({
  CopyApiCommandDropdown: () => null,
}));
vi.mock("@/components/ProxySelector", () => ({
  ProxySelector: () => <div data-testid="proxy-selector" />,
}));
vi.mock("@/routes/workflows/components/BrowserProfileSelector", () => ({
  BrowserProfileSelector: () => <div data-testid="browser-profile-selector" />,
}));
vi.mock("@/routes/workflows/components/BrowserProfileControl", () => ({
  BrowserProfileControl: () => <div data-testid="browser-profile-control" />,
}));
vi.mock("@/components/KeyValueInput", () => ({
  KeyValueInput: () => <div data-testid="key-value-input" />,
}));
vi.mock("@/components/ui/accordion", () => ({
  Accordion: ({ children }: { children: ReactNode }) => <div>{children}</div>,
  AccordionContent: ({ children }: { children: ReactNode }) => (
    <div>{children}</div>
  ),
  AccordionItem: ({ children }: { children: ReactNode }) => (
    <div>{children}</div>
  ),
  AccordionTrigger: ({ children }: { children: ReactNode }) => (
    <button type="button">{children}</button>
  ),
}));
vi.mock("@/components/ui/select", () => ({
  Select: ({
    children,
    onValueChange,
    ...props
  }: SelectHTMLAttributes<HTMLSelectElement> & {
    onValueChange: (value: string) => void;
  }) => (
    <select {...props} onChange={(event) => onValueChange(event.target.value)}>
      {children}
    </select>
  ),
  SelectContent: ({ children }: { children: ReactNode }) => <>{children}</>,
  SelectItem: ({ children, value }: { children: ReactNode; value: string }) => (
    <option value={value}>{children}</option>
  ),
  SelectTrigger: () => null,
  SelectValue: () => null,
}));

import {
  RunWorkflowForm,
  getRunWorkflowRequestBody,
  handleRunWorkflowSuccess,
  isOverrideProfilePicked,
  recordRecoveryGuidanceRetryCreated,
  type RunWorkflowFormType,
} from "./RunWorkflowForm";
import { WorkflowRunParameters } from "./WorkflowRunParameters";
import { getRerunNavigationState } from "./utils";

function formValues(
  overrides: Partial<RunWorkflowFormType>,
): RunWorkflowFormType {
  return {
    webhookCallbackUrl: "",
    proxyLocation: "RESIDENTIAL",
    browserSessionId: null,
    reuseBrowserSession: null,
    browserProfileId: null,
    cdpAddress: null,
    maxScreenshotScrolls: null,
    extraHttpHeaders: null,
    cdpConnectHeaders: null,
    runWith: "agent",
    aiFallback: true,
    ...overrides,
  } as unknown as RunWorkflowFormType;
}

function renderRunWorkflowForm(
  includeCatalog = true,
  cachedCatalogError = false,
  locationState: unknown = null,
) {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false, staleTime: Infinity },
      mutations: { retry: false },
    },
  });
  if (includeCatalog)
    queryClient.setQueryData(
      ["integrationCatalog", "org_test"],
      [
        {
          id: "google_drive",
          name: "Google Drive",
          status: "live",
          oauthProvider: "google",
          actions: [
            {
              id: "download_from_drive",
              name: "Download",
              description: "",
              inputs: {
                properties: { items: { type: "array", title: "Items" } },
                required: ["items"],
              },
            },
          ],
        },
        {
          id: "gmail",
          name: "Gmail",
          status: "live",
          oauthProvider: "google",
          actions: [
            {
              id: "send_email",
              name: "Send",
              description: "",
              inputs: {
                properties: {
                  recipients: { type: "array", title: "Recipients" },
                },
                required: ["recipients"],
              },
            },
          ],
        },
      ],
    );
  if (cachedCatalogError) {
    queryClient
      .getQueryCache()
      .build(queryClient, { queryKey: ["integrationCatalog", "org_test"] })
      .setState({ status: "error", error: new Error("catalog unavailable") });
  }
  return render(
    <QueryClientProvider client={queryClient}>
      <ActiveOrgContext.Provider value="org_test">
        <MemoryRouter
          initialEntries={[
            { pathname: "/workflows/wpid_test/run", state: locationState },
          ]}
        >
          <Routes>
            <Route
              path="/workflows/:workflowPermanentId/run"
              element={
                <RunWorkflowForm
                  workflowParameters={[]}
                  initialValues={{}}
                  initialSettings={{
                    proxyLocation: ProxyLocation.Residential,
                    webhookCallbackUrl: "",
                    reuseBrowserSession: false,
                    cdpAddress: null,
                    maxScreenshotScrolls: null,
                    extraHttpHeaders: null,
                    browserProfileId: null,
                    cdpConnectHeaders: null,
                    runWith: "agent",
                  }}
                />
              }
            />
          </Routes>
        </MemoryRouter>
      </ActiveOrgContext.Provider>
    </QueryClientProvider>,
  );
}

beforeAll(() => {
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  );
});

beforeEach(() => {
  mocks.integrationEnabled = false;
  mocks.workflowFetching = false;
  mocks.workflowError = false;
  mocks.liveWorkflowQuery = false;
  mocks.readCachedWorkflow = false;
  mocks.get.mockReset();
  mocks.navigate.mockReset();
  mocks.post.mockReset();
  mocks.post.mockResolvedValue({ data: { workflow_run_id: "wr_test" } });
});

afterEach(() => {
  cleanup();
});

afterAll(() => {
  vi.unstubAllGlobals();
});

describe("getRunWorkflowRequestBody — start-fresh vs profile override (flag-on)", () => {
  test.each([
    ["start fresh", "bp_x", true, undefined, null, true],
    ["profile override", "bp_x", false, undefined, "bp_x", false],
    ["no override", null, false, undefined, null, false],
    ["plain agent", "bp_x", false, null, "bp_x", false],
  ] as const)(
    "sends the expected profile for %s",
    (_label, profile, fresh, profileKey, expectedProfile, expectedFresh) => {
      const body = getRunWorkflowRequestBody(
        formValues({ browserProfileId: profile, startFreshBrowser: fresh }),
        [],
        profileKey,
        true,
      );
      expect(body.browser_profile_id).toBe(expectedProfile);
      expect(body.start_fresh_browser).toBe(expectedFresh);
    },
  );

  test("an attached live session suppresses start fresh (backend rejects the combo)", () => {
    const body = getRunWorkflowRequestBody(
      formValues({
        browserSessionId: "pbs_1",
        browserProfileId: "bp_x",
        startFreshBrowser: true,
      }),
      [],
      undefined,
      true,
    );
    expect(body.start_fresh_browser).toBe(false);
    expect(body.browser_session_id).toBe("pbs_1");
    expect(body.browser_profile_id).toBe("bp_x");
  });

  test("a per-input agent drops the rerun-seeded override (backend ranks it above the key)", () => {
    const body = getRunWorkflowRequestBody(
      formValues({ browserProfileId: "bp_x", startFreshBrowser: false }),
      [],
      "user_email",
      true,
    );
    expect(body.browser_profile_id).toBeNull();
  });
});

describe("RunWorkflowForm browser session reuse override", () => {
  test("maps Workflow default → On → Off → Workflow default into run payloads", async () => {
    renderRunWorkflowForm();

    const defaultOption = await screen.findByRole("option", {
      name: "Workflow default (currently off)",
    });
    const reuseSelect = defaultOption.parentElement as HTMLSelectElement;
    expect(reuseSelect.tagName).toBe("SELECT");
    expect(reuseSelect.value).toBe("workflow-default");
    const runButton = screen.getByRole("button", { name: "Run agent" });

    const submitAndExpectReuse = async (
      expected: boolean | null,
      expectedCallCount: number,
    ) => {
      fireEvent.click(runButton);
      await waitFor(() =>
        expect(mocks.post).toHaveBeenCalledTimes(expectedCallCount),
      );
      expect(mocks.post.mock.calls[expectedCallCount - 1]?.[1]).toMatchObject({
        reuse_browser_session: expected,
      });
      await waitFor(() =>
        expect(runButton.hasAttribute("disabled")).toBe(false),
      );
    };

    await submitAndExpectReuse(null, 1);

    fireEvent.change(reuseSelect, { target: { value: "on" } });
    expect(reuseSelect.value).toBe("on");
    await submitAndExpectReuse(true, 2);

    fireEvent.change(reuseSelect, { target: { value: "off" } });
    expect(reuseSelect.value).toBe("off");
    await submitAndExpectReuse(false, 3);

    fireEvent.change(reuseSelect, {
      target: { value: "workflow-default" },
    });
    expect(reuseSelect.value).toBe("workflow-default");
    await submitAndExpectReuse(null, 4);
    expect(
      mocks.post.mock.calls.map(([, body]) => body.reuse_browser_session),
    ).toEqual([null, true, false, null]);
  });
});

describe("RunWorkflowForm empty agent", () => {
  test("an agent with no blocks cannot be run and says why", async () => {
    const blocks = mocks.workflow.workflow_definition.blocks;
    mocks.workflow.workflow_definition.blocks = [];
    try {
      renderRunWorkflowForm();
      const runButton = await screen.findByRole("button", {
        name: "Run agent",
      });
      expect(runButton.hasAttribute("disabled")).toBe(true);
      expect(screen.getByText("This agent has no blocks yet")).toBeTruthy();
      fireEvent.click(runButton);
      expect(mocks.post).not.toHaveBeenCalled();
    } finally {
      mocks.workflow.workflow_definition.blocks = blocks;
    }
  });

  const makeDriveAction = () => ({
    block_type: "integration_action",
    label: "download",
    integration_id: "google_drive",
    action_id: "download_from_drive",
    connection_id: "account",
    inputs: { items: [] as string[] },
  });

  test("an agent with one block is runnable, after a confirm when an earlier send has no known outcome", async () => {
    const sent: RunRequestPayload[] = [];
    mocks.post.mockImplementation(async (_url, body) => {
      sent.push(body);
      return { data: { workflow_run_id: "wr_test" } };
    });
    renderRunWorkflowForm(
      true,
      false,
      getRerunNavigationState({
        outputs: {
          notify_output: { transport: "gmail", outcome: "accepted" },
          loop_output: [
            [{ send: { transport: "outlook", outcome: "unknown" } }],
          ],
        },
      }),
    );
    const runButton = await screen.findByRole("button", { name: "Run agent" });
    expect(runButton.hasAttribute("disabled")).toBe(false);
    expect(screen.queryByText("This agent has no blocks yet")).toBeNull();
    expect(screen.getByText(/^loop did not confirm/)).toBeTruthy();

    fireEvent.click(runButton);
    fireEvent.click(
      within(await screen.findByRole("dialog")).getByRole("button", {
        name: "Cancel",
      }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(sent).toEqual([]);

    fireEvent.click(runButton);
    fireEvent.click(
      within(await screen.findByRole("dialog")).getByRole("button", {
        name: "Run again anyway",
      }),
    );
    await waitFor(() => expect(sent).toHaveLength(1));
  });

  test("does not expose credentials or log disabled catalog errors", async () => {
    const original = mocks.workflow.workflow_definition.blocks;
    const savedAction = makeDriveAction();
    try {
      const consoleError = vi
        .spyOn(console, "error")
        .mockImplementation((message) => {
          if (
            message ===
            "Failed to load the integration catalog for run validation"
          )
            throw new Error("Disabled catalog validation logged an error");
        });
      try {
        mocks.workflow.workflow_definition.blocks = [savedAction];
        renderRunWorkflowForm(true, true);
        expect(
          screen
            .getByRole("button", { name: "Run agent" })
            .hasAttribute("disabled"),
        ).toBe(false);
        cleanup();

        mocks.integrationEnabled = true;
        mocks.workflowError = true;
        mocks.workflow.workflow_definition.blocks = original;
        renderRunWorkflowForm(true, true);
        expect(
          screen
            .getByRole("button", { name: "Run agent" })
            .hasAttribute("disabled"),
        ).toBe(false);
        cleanup();
      } finally {
        consoleError.mockRestore();
      }

      mocks.workflowError = false;
      mocks.integrationEnabled = true;
      mocks.workflow.workflow_definition.blocks = [savedAction];
      savedAction.inputs = { items: [] };
      const catalogFailure = new AxiosError(
        "catalog unavailable",
        "ERR_NETWORK",
      );
      catalogFailure.config = {
        headers: new AxiosHeaders({ Authorization: "Bearer synthetic-secret" }),
      };
      const loggedDetails: string[] = [];
      const safeLogger = vi
        .spyOn(console, "error")
        .mockImplementation((_message, details) => {
          loggedDetails.push(String(JSON.stringify(details)));
        });
      try {
        mocks.get.mockImplementation((path: string) =>
          path === "/integrations"
            ? Promise.reject(catalogFailure)
            : Promise.resolve({ data: [] }),
        );
        renderRunWorkflowForm(false);
        await waitFor(() =>
          expect(
            screen
              .getByRole("button", { name: "Run agent" })
              .hasAttribute("disabled"),
          ).toBe(false),
        );
        expect(screen.queryByText("download: Items is required.")).toBeNull();
        await waitFor(() =>
          expect(loggedDetails).toContain('{"code":"ERR_NETWORK"}'),
        );
        expect(loggedDetails.join(" ")).not.toContain("synthetic-secret");
        cleanup();
      } finally {
        safeLogger.mockRestore();
      }
    } finally {
      mocks.workflow.workflow_definition.blocks = original;
      mocks.integrationEnabled = false;
      mocks.workflowFetching = false;
      mocks.workflowError = false;
      mocks.readCachedWorkflow = false;
      mocks.liveWorkflowQuery = false;
    }
  });

  test("validates saved app actions when integration updates are enabled", async () => {
    const original = mocks.workflow.workflow_definition.blocks;
    const savedAction = makeDriveAction();
    try {
      mocks.integrationEnabled = true;
      mocks.workflowError = true;
      savedAction.inputs = { items: ["file"] };
      mocks.workflow.workflow_definition.blocks = [savedAction];
      renderRunWorkflowForm();
      expect(
        screen
          .getByRole("button", { name: "Run agent" })
          .hasAttribute("disabled"),
      ).toBe(true);
      expect(
        screen.getByText("Unable to validate app actions. Please try again."),
      ).toBeTruthy();
      fireEvent.click(screen.getByRole("button", { name: "Retry" }));
      await waitFor(() =>
        expect(
          screen
            .getByRole("button", { name: "Run agent" })
            .hasAttribute("disabled"),
        ).toBe(false),
      );
      cleanup();
      mocks.workflowError = false;
      mocks.integrationEnabled = false;
      savedAction.inputs = { items: [] };
      mocks.workflow.workflow_definition.blocks = [savedAction];
      renderRunWorkflowForm();
      expect(
        screen
          .getByRole("button", { name: "Run agent" })
          .hasAttribute("disabled"),
      ).toBe(false);
      cleanup();

      mocks.integrationEnabled = true;
      renderRunWorkflowForm();
      expect(
        await screen.findByText("download: Items is required."),
      ).toBeTruthy();
      expect(
        screen
          .getByRole("button", { name: "Run agent" })
          .hasAttribute("disabled"),
      ).toBe(true);
      cleanup();

      savedAction.inputs = { items: ["file"] };
      mocks.workflowFetching = true;
      renderRunWorkflowForm();
      expect(
        screen
          .getByRole("button", { name: "Run agent" })
          .hasAttribute("disabled"),
      ).toBe(true);
      cleanup();
      mocks.workflowFetching = false;
      renderRunWorkflowForm();
      await waitFor(() =>
        expect(
          screen
            .getByRole("button", { name: "Run agent" })
            .hasAttribute("disabled"),
        ).toBe(false),
      );
      expect(screen.queryByText("download: Items is required.")).toBeNull();
      cleanup();

      mocks.workflow.workflow_definition.blocks = [
        {
          block_type: "integration_action",
          label: "send",
          integration_id: "gmail",
          action_id: "send_email",
          connection_id: "account",
          inputs: { recipients: [] },
        },
      ];
      renderRunWorkflowForm();
      expect(
        await screen.findByText("send: Recipients is required."),
      ).toBeTruthy();
      expect(
        screen
          .getByRole("button", { name: "Run agent" })
          .hasAttribute("disabled"),
      ).toBe(true);
      cleanup();
      for (const extra of [
        { reply_to_message_id: "message-id" },
        { cc: ["cc@example.test"] },
        { bcc: ["bcc@example.test"] },
      ]) {
        mocks.workflow.workflow_definition.blocks = [
          {
            block_type: "integration_action",
            label: "send",
            integration_id: "gmail",
            action_id: "send_email",
            connection_id: "account",
            inputs: { recipients: [], ...extra },
          },
        ];
        renderRunWorkflowForm();
        await waitFor(() =>
          expect(
            screen
              .getByRole("button", { name: "Run agent" })
              .hasAttribute("disabled"),
          ).toBe(false),
        );
        expect(screen.queryByText("send: Recipients is required.")).toBeNull();
        cleanup();
      }
    } finally {
      mocks.workflow.workflow_definition.blocks = original;
      mocks.integrationEnabled = false;
      mocks.workflowFetching = false;
      mocks.workflowError = false;
      mocks.readCachedWorkflow = false;
      mocks.liveWorkflowQuery = false;
    }
  });

  test("validates the saved version selected during navigation", async () => {
    const original = mocks.workflow.workflow_definition.blocks;
    const savedAction = makeDriveAction();
    try {
      mocks.integrationEnabled = true;
      // Exercise the navigation decision with the real run-form query and a stale cached definition.
      mocks.readCachedWorkflow = true;
      for (const [choice, savedItems, draftItems, expectedBlocked] of [
        ["discard", [], ["file"], true],
        ["discard", ["file"], [], false],
        ["save", [], ["file"], false],
      ] as const) {
        let saved = {
          ...mocks.workflow,
          workflow_definition: {
            ...mocks.workflow.workflow_definition,
            blocks: [{ ...savedAction, inputs: { items: [...savedItems] } }],
          },
        };
        const draft = {
          ...saved,
          workflow_definition: {
            ...saved.workflow_definition,
            blocks: [{ ...savedAction, inputs: { items: [...draftItems] } }],
          },
        };
        mocks.get.mockImplementation(async (path: string) => ({
          data: path === "/workflows/wpid_test" ? saved : [],
        }));
        const client = new QueryClient({
          defaultOptions: { queries: { retry: false, staleTime: Infinity } },
        });
        client.setQueryData(["workflow", "wpid_test"], draft);
        client.setQueryData(
          ["integrationCatalog", "org_test"],
          [
            {
              id: "google_drive",
              name: "Google Drive",
              status: "live",
              oauthProvider: "google",
              actions: [
                {
                  id: "download_from_drive",
                  name: "Download",
                  description: "",
                  inputs: {
                    properties: { items: { type: "array", title: "Items" } },
                    required: ["items"],
                  },
                },
              ],
            },
          ],
        );
        const EditorDecision = () => {
          const blocker = useBlocker(true);
          return (
            <>
              <Link to="/workflows/wpid_test/run">Run</Link>
              {blocker.state === "blocked" && (
                <>
                  <button
                    onClick={() => {
                      saved = draft;
                      blocker.proceed();
                    }}
                  >
                    Save changes
                  </button>
                  <button onClick={() => blocker.proceed()}>
                    Continue without saving
                  </button>
                </>
              )}
            </>
          );
        };
        const router = createMemoryRouter(
          [
            { path: "/edit", element: <EditorDecision /> },
            {
              path: "/workflows/:workflowPermanentId/run",
              element: <WorkflowRunParameters />,
            },
          ],
          { initialEntries: ["/edit"] },
        );
        const view = render(
          <QueryClientProvider client={client}>
            <ActiveOrgContext.Provider value="org_test">
              <RouterProvider router={router} />
            </ActiveOrgContext.Provider>
          </QueryClientProvider>,
        );
        fireEvent.click(screen.getByRole("link", { name: "Run" }));
        fireEvent.click(
          screen.getByRole("button", {
            name:
              choice === "save" ? "Save changes" : "Continue without saving",
          }),
        );
        const run = await screen.findByRole("button", { name: "Run agent" });
        await waitFor(() =>
          expect(run.hasAttribute("disabled")).toBe(expectedBlocked),
        );
        expect(
          Boolean(screen.queryByText("download: Items is required.")),
        ).toBe(expectedBlocked);
        view.unmount();
        client.clear();
      }
    } finally {
      mocks.workflow.workflow_definition.blocks = original;
      mocks.integrationEnabled = false;
      mocks.workflowFetching = false;
      mocks.workflowError = false;
      mocks.readCachedWorkflow = false;
      mocks.liveWorkflowQuery = false;
    }
  });

  test("initializes run settings from the first settled refresh", async () => {
    const original = mocks.workflow.workflow_definition.blocks;
    const savedAction = makeDriveAction();
    try {
      mocks.integrationEnabled = undefined;
      mocks.liveWorkflowQuery = true;
      const cached = {
        ...mocks.workflow,
        webhook_callback_url: "https://cached.example.test/hook",
        max_screenshot_scrolls: 2,
        workflow_definition: {
          ...mocks.workflow.workflow_definition,
          blocks: [{ ...savedAction, inputs: { items: ["file"] } }],
          parameters: [] as Array<{
            key: string;
            parameter_type: "workflow";
            workflow_parameter_type: "boolean";
            default_value: null;
          }>,
        },
      };
      let resolveInitial:
        | ((value: { data: typeof cached }) => void)
        | undefined;
      mocks.get.mockImplementation((path: string) => {
        if (path !== "/workflows/wpid_test")
          return Promise.resolve({ data: [] });
        return new Promise((resolve) => {
          resolveInitial = resolve;
        });
      });
      const initialClient = new QueryClient({
        defaultOptions: { queries: { retry: false, staleTime: 300_000 } },
      });
      initialClient.setQueryData(["workflow", "wpid_test"], cached);
      initialClient.setQueryData(
        ["integrationCatalog", "org_test"],
        [
          {
            id: "google_drive",
            name: "Google Drive",
            status: "live",
            oauthProvider: "google",
            actions: [
              {
                id: "download_from_drive",
                name: "Download",
                inputs: {
                  properties: { items: { type: "array", title: "Items" } },
                  required: ["items"],
                },
              },
            ],
          },
        ],
      );
      const initialTree = () => (
        <QueryClientProvider client={initialClient}>
          <ActiveOrgContext.Provider value="org_test">
            <MemoryRouter initialEntries={["/workflows/wpid_test/run"]}>
              <Routes>
                <Route
                  path="/workflows/:workflowPermanentId/run"
                  element={<WorkflowRunParameters />}
                />
              </Routes>
            </MemoryRouter>
          </ActiveOrgContext.Provider>
        </QueryClientProvider>
      );
      const initialView = render(initialTree());
      expect(screen.queryByRole("button", { name: "Run agent" })).toBeNull();
      mocks.integrationEnabled = true;
      initialView.rerender(initialTree());
      await waitFor(() => expect(resolveInitial).toBeDefined());
      expect(screen.queryByRole("button", { name: "Run agent" })).toBeNull();
      await act(async () =>
        resolveInitial?.({
          data: {
            ...cached,
            webhook_callback_url: "https://fresh.example.test/hook",
            workflow_definition: {
              ...cached.workflow_definition,
              blocks: [{ ...savedAction, inputs: { items: [] } }],
            },
          },
        }),
      );
      expect(
        ((await screen.findByPlaceholderText("https://")) as HTMLInputElement)
          .value,
      ).toBe("https://fresh.example.test/hook");
      expect(
        await screen.findByText("download: Items is required."),
      ).toBeTruthy();
      expect(
        screen
          .getByRole("button", { name: "Run agent" })
          .hasAttribute("disabled"),
      ).toBe(true);
      const blockedRun = screen.getByRole("button", { name: "Run agent" });
      mocks.integrationEnabled = undefined;
      initialView.rerender(initialTree());
      expect(screen.getByRole("button", { name: "Run agent" })).toBe(
        blockedRun,
      );
      expect(blockedRun.hasAttribute("disabled")).toBe(true);
      expect(screen.getByText("download: Items is required.")).toBeTruthy();
      mocks.integrationEnabled = true;
      initialView.rerender(initialTree());
      act(() => {
        initialClient.setQueryData(["workflow", "wpid_test"], {
          ...cached,
          workflow_definition: {
            ...cached.workflow_definition,
            parameters: [
              {
                key: "required_boolean",
                parameter_type: "workflow",
                workflow_parameter_type: "boolean",
                default_value: null,
              },
            ],
          },
        });
      });
      expect(await screen.findByText("This field is required")).toBeTruthy();
      expect(screen.queryByText("download: Items is required.")).toBeNull();
      expect(
        screen
          .getByRole("button", { name: "Run agent" })
          .hasAttribute("disabled"),
      ).toBe(true);
      initialView.unmount();
      initialClient.clear();
    } finally {
      mocks.workflow.workflow_definition.blocks = original;
      mocks.integrationEnabled = false;
      mocks.workflowFetching = false;
      mocks.workflowError = false;
      mocks.readCachedWorkflow = false;
      mocks.liveWorkflowQuery = false;
    }
  });

  test("preserves edited inputs and validates refreshed defaults across retry", async () => {
    const original = mocks.workflow.workflow_definition.blocks;
    const savedAction = makeDriveAction();
    try {
      mocks.integrationEnabled = true;
      mocks.liveWorkflowQuery = true;
      const cached = {
        ...mocks.workflow,
        webhook_callback_url: "https://cached.example.test/hook",
        max_screenshot_scrolls: 2,
        workflow_definition: {
          ...mocks.workflow.workflow_definition,
          blocks: [{ ...savedAction, inputs: { items: ["file"] } }],
          parameters: [] as Array<{
            key: string;
            parameter_type: "workflow";
            workflow_parameter_type: "boolean";
            default_value: null;
          }>,
        },
      };
      let rejectRetry: (error: Error) => void = () => {};
      let resolveRetry: (value: { data: typeof cached }) => void = () => {};
      let failuresRemaining = 2;
      mocks.get.mockImplementation((path: string) => {
        if (path !== "/workflows/wpid_test")
          return Promise.resolve({ data: [] });
        if (failuresRemaining > 0) {
          failuresRemaining -= 1;
          return Promise.reject(new Error("workflow unavailable"));
        }
        return new Promise((resolve, reject) => {
          resolveRetry = resolve;
          rejectRetry = reject;
        });
      });
      const client = new QueryClient({
        defaultOptions: { queries: { retry: false, staleTime: 0 } },
      });
      client.setQueryData(["workflow", "wpid_test"], cached, { updatedAt: 1 });
      client.setQueryData(
        ["integrationCatalog", "org_test"],
        [
          {
            id: "google_drive",
            name: "Google Drive",
            status: "live",
            oauthProvider: "google",
            actions: [
              {
                id: "download_from_drive",
                name: "Download",
                description: "",
                inputs: {
                  properties: { items: { type: "array", title: "Items" } },
                  required: ["items"],
                },
              },
            ],
          },
        ],
      );
      const view = render(
        <QueryClientProvider client={client}>
          <ActiveOrgContext.Provider value="org_test">
            <MemoryRouter initialEntries={["/workflows/wpid_test/run"]}>
              <Routes>
                <Route
                  path="/workflows/:workflowPermanentId/run"
                  element={<WorkflowRunParameters />}
                />
              </Routes>
            </MemoryRouter>
          </ActiveOrgContext.Provider>
        </QueryClientProvider>,
      );
      await screen.findByRole("button", { name: "Retry" });
      const webhook = screen.getByPlaceholderText(
        "https://",
      ) as HTMLInputElement;
      fireEvent.change(webhook, {
        target: { value: "https://example.test/hook" },
      });
      webhook.focus();
      fireEvent.click(screen.getByRole("button", { name: "Retry" }));
      await waitFor(() =>
        expect(
          client.getQueryState(["workflow", "wpid_test"])?.fetchStatus,
        ).toBe("fetching"),
      );
      expect(screen.getByPlaceholderText("https://")).toBe(webhook);
      expect(webhook.value).toBe("https://example.test/hook");
      expect(document.activeElement).toBe(webhook);
      expect(screen.getByRole("status").textContent).toBe("Refreshing agent…");
      expect(
        screen
          .getByRole("button", { name: "Retrying…" })
          .hasAttribute("disabled"),
      ).toBe(true);
      expect(
        screen
          .getByRole("button", { name: "Run agent" })
          .hasAttribute("disabled"),
      ).toBe(true);
      await act(async () => rejectRetry(new Error("workflow unavailable")));
      await screen.findByRole("button", { name: "Retry" });
      expect(screen.getByPlaceholderText("https://")).toBe(webhook);
      expect(webhook.value).toBe("https://example.test/hook");
      expect(document.activeElement).toBe(webhook);
      expect(client.getQueryState(["workflow", "wpid_test"])?.fetchStatus).toBe(
        "idle",
      );
      const scrolls = screen.getByRole("spinbutton", {
        name: /max screenshot scrolls/i,
      }) as HTMLInputElement;
      expect(scrolls.value).toBe("2");
      fireEvent.click(screen.getByRole("button", { name: "Retry" }));
      await waitFor(() =>
        expect(
          client.getQueryState(["workflow", "wpid_test"])?.fetchStatus,
        ).toBe("fetching"),
      );
      await act(async () =>
        resolveRetry({
          data: {
            ...cached,
            webhook_callback_url: "https://refreshed.example.test/hook",
            max_screenshot_scrolls: 7,
            workflow_definition: {
              ...cached.workflow_definition,
              parameters: [
                {
                  key: "required_boolean",
                  parameter_type: "workflow",
                  workflow_parameter_type: "boolean",
                  default_value: null,
                },
              ],
            },
          },
        }),
      );
      await waitFor(() => expect(scrolls.value).toBe("7"));
      expect(webhook.value).toBe("https://example.test/hook");
      expect(document.activeElement).toBe(webhook);
      expect(await screen.findByText("This field is required")).toBeTruthy();
      expect(
        screen
          .getByRole("button", { name: "Run agent" })
          .hasAttribute("disabled"),
      ).toBe(true);
      view.unmount();
      client.clear();
    } finally {
      mocks.workflow.workflow_definition.blocks = original;
      mocks.integrationEnabled = false;
      mocks.workflowFetching = false;
      mocks.workflowError = false;
      mocks.readCachedWorkflow = false;
      mocks.liveWorkflowQuery = false;
    }
  });

  test("keeps legacy run form behavior when updates are disabled", async () => {
    const original = mocks.workflow.workflow_definition.blocks;
    const savedAction = makeDriveAction();
    try {
      mocks.liveWorkflowQuery = true;
      const cached = {
        ...mocks.workflow,
        webhook_callback_url: "https://cached.example.test/hook",
        max_screenshot_scrolls: 2,
        workflow_definition: {
          ...mocks.workflow.workflow_definition,
          blocks: [{ ...savedAction, inputs: { items: ["file"] } }],
          parameters: [] as Array<{
            key: string;
            parameter_type: "workflow";
            workflow_parameter_type: "boolean";
            default_value: null;
          }>,
        },
      };
      mocks.integrationEnabled = undefined;
      let resolveOff: ((value: { data: typeof cached }) => void) | undefined;
      mocks.get.mockImplementation((path: string) => {
        if (path !== "/workflows/wpid_test")
          return Promise.resolve({ data: [] });
        return new Promise((resolve) => {
          resolveOff = resolve;
        });
      });
      const offClient = new QueryClient({
        defaultOptions: { queries: { retry: false, staleTime: 300_000 } },
      });
      offClient.setQueryData(["workflow", "wpid_test"], cached);
      const offTree = () => (
        <QueryClientProvider client={offClient}>
          <ActiveOrgContext.Provider value="org_test">
            <MemoryRouter initialEntries={["/workflows/wpid_test/run"]}>
              <Routes>
                <Route
                  path="/workflows/:workflowPermanentId/run"
                  element={<WorkflowRunParameters />}
                />
              </Routes>
            </MemoryRouter>
          </ActiveOrgContext.Provider>
        </QueryClientProvider>
      );
      const offView = render(offTree());
      expect(screen.queryByRole("button", { name: "Run agent" })).toBeNull();
      mocks.integrationEnabled = false;
      offView.rerender(offTree());
      const offWebhook = (await screen.findByPlaceholderText(
        "https://",
      )) as HTMLInputElement;
      fireEvent.change(offWebhook, {
        target: { value: "https://edited.example.test/hook" },
      });
      offWebhook.focus();
      mocks.integrationEnabled = undefined;
      offView.rerender(offTree());
      expect(screen.getByPlaceholderText("https://")).toBe(offWebhook);
      expect(offWebhook.value).toBe("https://edited.example.test/hook");
      expect(document.activeElement).toBe(offWebhook);
      mocks.integrationEnabled = false;
      offView.rerender(offTree());
      act(() => {
        offClient.setQueryData(["workflow", "wpid_test"], {
          ...cached,
          title: "Updated workflow",
          webhook_callback_url: "https://changed.example.test/hook",
          max_screenshot_scrolls: 7,
        });
      });
      await screen.findByRole("heading", { name: "Inputs - Updated workflow" });
      expect(offWebhook.value).toBe("https://edited.example.test/hook");
      expect(
        (
          screen.getByRole("spinbutton", {
            name: /max screenshot scrolls/i,
          }) as HTMLInputElement
        ).value,
      ).toBe("2");

      resolveOff = undefined;
      act(() => {
        void offClient.refetchQueries({ queryKey: ["workflow", "wpid_test"] });
      });
      await waitFor(() => expect(resolveOff).toBeDefined());
      await waitFor(() =>
        expect(screen.queryByRole("button", { name: "Run agent" })).toBeNull(),
      );
      await act(async () => resolveOff?.({ data: cached }));
      expect(
        await screen.findByRole("button", { name: "Run agent" }),
      ).toBeTruthy();
      offView.unmount();
      offClient.clear();
    } finally {
      mocks.workflow.workflow_definition.blocks = original;
      mocks.integrationEnabled = false;
      mocks.workflowFetching = false;
      mocks.workflowError = false;
      mocks.readCachedWorkflow = false;
      mocks.liveWorkflowQuery = false;
    }
  });
});

describe("RunWorkflowForm login parameter bindings", () => {
  test("a login with plain string parameters is runnable", async () => {
    const blocks = mocks.workflow.workflow_definition.blocks;
    mocks.workflow.workflow_definition.blocks = [
      {
        block_type: "login",
        label: "login",
        url: "https://example.com/login",
        parameters: [
          {
            key: "username",
            parameter_type: "workflow",
            workflow_parameter_type: "string",
          },
          {
            key: "password",
            parameter_type: "workflow",
            workflow_parameter_type: "string",
          },
        ],
      },
    ];
    try {
      renderRunWorkflowForm();
      const runButton = await screen.findByRole("button", {
        name: "Run agent",
      });
      expect(runButton.hasAttribute("disabled")).toBe(false);
    } finally {
      mocks.workflow.workflow_definition.blocks = blocks;
    }
  });

  test("a login with no bound parameters remains blocked", async () => {
    const blocks = mocks.workflow.workflow_definition.blocks;
    mocks.workflow.workflow_definition.blocks = [
      {
        block_type: "login",
        label: "login",
        url: "https://example.com/login",
        parameters: [],
      },
    ];
    try {
      renderRunWorkflowForm();
      const runButton = await screen.findByRole("button", {
        name: "Run agent",
      });
      expect(runButton.hasAttribute("disabled")).toBe(true);
      fireEvent.click(runButton);
      expect(mocks.post).not.toHaveBeenCalled();
    } finally {
      mocks.workflow.workflow_definition.blocks = blocks;
    }
  });
});

describe("getRunWorkflowRequestBody — flag-off browser-memory payload", () => {
  test("flag-off omits start_fresh_browser and sends browser-session reuse", () => {
    const body = getRunWorkflowRequestBody(
      formValues({ browserProfileId: "bp_x", startFreshBrowser: false }),
      [],
      "user_email",
      false,
    );
    expect(body).toEqual({
      data: {},
      proxy_location: "RESIDENTIAL",
      browser_session_id: null,
      reuse_browser_session: null,
      browser_profile_id: "bp_x",
      browser_address: null,
      run_with: "agent",
      ai_fallback: true,
    });
  });
});

describe("isOverrideProfilePicked — Start-fresh mutual exclusion", () => {
  test("a per-input rerun does not count as a picked override (Start-fresh stays enabled)", () => {
    expect(isOverrideProfilePicked("bp_x", "user_email", true)).toBe(false);
  });

  test("a plain rerun counts as a picked override (Start-fresh disabled)", () => {
    expect(isOverrideProfilePicked("bp_x", null, true)).toBe(true);
  });

  test("no override is never a picked override", () => {
    expect(isOverrideProfilePicked(null, "user_email", true)).toBe(false);
    expect(isOverrideProfilePicked("", null, true)).toBe(false);
  });
});

describe("recordRecoveryGuidanceRetryCreated", () => {
  test("emits retry_created and produces full navigation only after a returned run id", () => {
    vi.clearAllMocks();
    const context: RecoveryGuidanceTelemetryContext = {
      organizationId: "org_opaque",
      experimentVersion: "sky-13471-recovery-guidance-v1",
      arm: "treatment",
      eligibleRunId: "wr_failure",
      failureCategory: "AUTH_FAILURE",
    };

    expect(recordRecoveryGuidanceRetryCreated(context, undefined)).toBeNull();
    expect(recordRecoveryGuidanceRetryCreated(context, "")).toBeNull();
    expect(recordRecoveryGuidanceRetryCreated(context, "   ")).toBeNull();
    expect(posthog.capture).not.toHaveBeenCalled();

    const recoveryGuidanceRetry = recordRecoveryGuidanceRetryCreated(
      context,
      "wr_retry",
    );
    expect(recoveryGuidanceRetry).toEqual({
      ...context,
      retryRunId: "wr_retry",
    });
    expect(
      getRecoveryGuidanceRetryNavigation({
        recoveryGuidanceRetry,
      }),
    ).toEqual(recoveryGuidanceRetry);
    expect(posthog.capture).toHaveBeenCalledWith(
      "retry_created",
      expect.objectContaining({
        eligible_run_id: "wr_failure",
        retry_run_id: "wr_retry",
        path_id: "retry",
      }),
    );
    expect(posthog.capture).not.toHaveBeenCalledWith(
      "retry_started",
      expect.anything(),
    );
  });
});

describe("handleRunWorkflowSuccess", () => {
  test("preserves success effects for a malformed run id without emitting telemetry", () => {
    vi.clearAllMocks();
    const onStarted = vi.fn();
    const onNavigate = vi.fn();

    handleRunWorkflowSuccess(
      undefined,
      {
        organizationId: "org_opaque",
        experimentVersion: "sky-13471-recovery-guidance-v1",
        arm: "treatment",
        eligibleRunId: "wr_failure",
        failureCategory: "AUTH_FAILURE",
      },
      { onStarted, onNavigate },
    );

    expect(onStarted).toHaveBeenCalledOnce();
    expect(onNavigate).toHaveBeenCalledWith(undefined, null);
    expect(posthog.capture).not.toHaveBeenCalled();
  });
});
