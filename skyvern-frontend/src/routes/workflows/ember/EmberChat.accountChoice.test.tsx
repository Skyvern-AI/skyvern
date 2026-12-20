import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ComponentProps } from "react";
import { MemoryRouter } from "react-router-dom";
import type { QuestionInteraction } from "./emberTypes";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { Status } from "@/api/types";
import { FeatureFlagContext } from "@/hooks/useFeatureFlag";
import { useEmberHeaderStore } from "@/store/useEmberHeaderStore";

type StreamBody = {
  message: string;
  mode?: "build";
  idempotency_key?: string | null;
  selected_connected_account_id?: string | null;
  supports_connection_card?: boolean;
};
type StreamCall = {
  body: StreamBody;
  onMessage: (payload: unknown) => boolean;
  resolve: () => void;
};

const {
  streamCalls,
  postStreaming,
  historyResponse,
  workflowRunQueryMock,
  clientPost,
} = vi.hoisted(() => {
  const calls: StreamCall[] = [];
  const streaming = vi.fn(
    (
      _path: string,
      body: StreamBody,
      onMessage: (payload: unknown) => boolean,
    ) =>
      new Promise<void>((resolve) => {
        calls.push({ body, onMessage, resolve });
      }),
  );
  return {
    streamCalls: calls,
    postStreaming: streaming,
    historyResponse: {
      data: {
        workflow_copilot_chat_id: null as string | null,
        chat_history: [] as unknown[],
        proposed_workflow: null,
        auto_accept: false,
      } as {
        workflow_copilot_chat_id: string | null;
        chat_history: unknown[];
        proposed_workflow: null;
        auto_accept: boolean;
        question_interactions?: QuestionInteraction[];
      },
    },
    workflowRunQueryMock: vi.fn(),
    clientPost: vi.fn().mockResolvedValue({}),
  };
});

vi.mock("posthog-js/react", () => ({ useFeatureFlagEnabled: () => true }));
vi.mock("@/api/sse", () => ({
  getSseClient: vi.fn().mockResolvedValue({ postStreaming }),
}));
vi.mock("@/api/AxiosClient", () => ({
  getClient: vi.fn().mockResolvedValue({
    get: vi.fn().mockImplementation(() => Promise.resolve(historyResponse)),
    post: clientPost,
  }),
}));
vi.mock("@/hooks/useCredentialGetter", () => ({
  useCredentialGetter: () => null,
}));
vi.mock("@/components/ui/use-toast", () => ({ toast: vi.fn() }));
vi.mock("react-router-dom", async (importOriginal) => {
  const actual = await importOriginal<typeof import("react-router-dom")>();
  return {
    ...actual,
    useParams: () => ({ workflowPermanentId: "wpid_1" }),
    useSearchParams: () => [new URLSearchParams(), vi.fn()],
    useNavigate: () => vi.fn(),
    useLocation: () => ({
      pathname: "/",
      search: "",
      hash: "",
      state: null,
      key: "default",
    }),
  };
});

vi.mock("./cards/ConnectionCard", async () => {
  const { useEffect } = await import("react");
  return {
    ConnectionCard: ({
      card,
      disabled,
      onSelect,
      selectedConnectionId,
      onSelectionShown,
    }: {
      card: { integrationId: string };
      disabled?: boolean;
      onSelect?: (id: string) => void;
      selectedConnectionId?: string | null;
      onSelectionShown?: (choice: {
        connection_id: string;
        name: string;
        state: string;
        email_address: string | null;
      }) => void;
    }) => {
      // The real card names the picked account from its credential rows.
      useEffect(() => {
        if (selectedConnectionId)
          onSelectionShown?.({
            connection_id: selectedConnectionId,
            name: "Mail",
            state: "active",
            email_address: "m***@example.com",
          });
      }, [selectedConnectionId, onSelectionShown]);
      return (
        <div data-testid={`card-${card.integrationId}`}>
          Connection card
          <button disabled={disabled} onClick={() => onSelect?.("goac_notice")}>
            Select notice account
          </button>
        </div>
      );
    },
  };
});

const saveData = {
  title: "Test WF",
  workflow: {
    workflow_id: "wf_1",
    workflow_permanent_id: "wpid_1",
    description: "",
    totp_verification_url: null,
    is_saved_task: false,
    status: "published",
  },
  settings: {
    proxyLocation: null,
    webhookCallbackUrl: null,
    persistBrowserSession: false,
    pinSavedSessionIp: false,
    browserProfileId: null,
    browserProfileKey: null,
    model: null,
    maxScreenshotScrolls: null,
    extraHttpHeaders: null,
    runWith: "agent",
    scriptCacheKey: "",
    aiFallback: true,
    codeVersion: 2,
    runSequentially: false,
    sequentialKey: null,
  },
  parameters: [],
  blocks: [],
  workflowDefinitionVersion: 1,
};

vi.mock("@/store/WorkflowHasChangesStore", () => {
  const state = { getSaveData: () => saveData, setSaveBlockedReason: () => {} };
  return {
    useWorkflowHasChangesStore: Object.assign(() => state, {
      getState: () => state,
    }),
  };
});
vi.mock("@/routes/workflows/hooks/useWorkflowRunQuery", () => ({
  useWorkflowRunQueries: (ids: readonly string[]) =>
    ids.map(() => ({ data: undefined })),
  useWorkflowRunQuery: (options?: { workflowRunId?: string }) =>
    workflowRunQueryMock(options),
}));

import { EmberChat, canonicalRecoveriesByWorkflow } from "./EmberChat";

const choices = [
  {
    connection_id: "goac_2",
    name: "Google Sheets",
    state: "error",
    email_address: "second@example.test",
  },
  {
    connection_id: "goac_1",
    name: "Google Sheets",
    state: "active",
    email_address: null,
  },
];

function narrativePayload(includeChoices = true, accountChoices = choices) {
  return {
    turnId: "turn-choice",
    turnIndex: 0,
    responseType: "ASK_QUESTION",
    designStarted: true,
    designEnded: true,
    draft: null,
    blocks: [],
    terminal: "response",
    terminalMessage: "Which account should I use?",
    narrativeSummary: "Which account should I use?",
    priorBlockCount: 0,
    designActivity: [],
    startedAt: "2026-08-15T00:00:00Z",
    endedAt: "2026-08-15T00:00:01Z",
    ...(includeChoices ? { connectedAccountChoices: accountChoices } : {}),
  };
}

function chatElement(props: ComponentProps<typeof EmberChat> = {}) {
  return (
    <FeatureFlagContext.Provider value={() => false}>
      <EmberChat {...props} />
    </FeatureFlagContext.Provider>
  );
}

async function renderChat() {
  const view = render(chatElement());
  // The composer renders before the history load lands; the mocked load resolves in microtasks,
  // so one act() turn applies it without racing React's scheduler.
  await act(async () => {});
  await waitFor(() => expect(screen.getByRole("textbox")).toBeTruthy());
  return view;
}

async function submit(message: string) {
  const textbox = screen.getByRole("textbox");
  fireEvent.change(textbox, { target: { value: message } });
  await act(async () => fireEvent.keyDown(textbox, { key: "Enter" }));
}

async function finishChoiceAsk(accountChoices = choices) {
  await submit("build a Sheets workflow");
  await waitFor(() => expect(postStreaming).toHaveBeenCalledTimes(1));
  await act(async () => {
    streamCalls[0]!.onMessage({
      type: "response",
      workflow_copilot_chat_id: "chat-1",
      message: "Which account should I use?",
      updated_workflow: null,
      response_time: "2026-08-15T00:00:01Z",
      proposal_disposition: "no_proposal",
      narrative_payload: narrativePayload(true, accountChoices),
    });
    streamCalls[0]!.resolve();
  });
}

beforeEach(() => {
  HTMLElement.prototype.scrollIntoView = vi.fn();
  HTMLElement.prototype.scrollTo = vi.fn();
  streamCalls.length = 0;
  postStreaming.mockClear();
  historyResponse.data = {
    workflow_copilot_chat_id: null,
    chat_history: [],
    proposed_workflow: null,
    auto_accept: false,
  };
  workflowRunQueryMock.mockReset();
  workflowRunQueryMock.mockReturnValue({ data: undefined });
  clientPost.mockReset();
  clientPost.mockResolvedValue({});
});

afterEach(() => {
  cleanup();
  canonicalRecoveriesByWorkflow.clear();
});

describe("EmberChat connected account choices", () => {
  it("restores separate connection cards after reload and advertises the card", async () => {
    historyResponse.data = {
      workflow_copilot_chat_id: "chat-1",
      proposed_workflow: null,
      auto_accept: false,
      chat_history: [
        {
          sender: "ai",
          content: "Connect both accounts below.",
          created_at: "2026-08-15T00:00:01Z",
          narrative_payload: {
            ...narrativePayload(false),
            connectionCards: [
              {
                integrationId: "gmail",
                integrationName: "Gmail",
                provider: "google",
                scopeProfile: "gmail",
                requiredScopes: [],
                reconnectConnectionId: null,
              },
              {
                integrationId: "outlook",
                integrationName: "Outlook",
                provider: "microsoft",
                scopeProfile: "outlook",
                requiredScopes: [],
                reconnectConnectionId: null,
              },
            ],
          },
        },
      ],
    };
    await renderChat();

    expect(screen.getByTestId("card-gmail")).toBeTruthy();
    expect(screen.getByTestId("card-outlook")).toBeTruthy();

    await submit("connect them");
    await waitFor(() => expect(postStreaming).toHaveBeenCalledTimes(1));
    expect(streamCalls[0]?.body.supports_connection_card).toBe(true);
  });

  it("renders a readable receipt for a connection made after the card's turn", async () => {
    historyResponse.data = {
      workflow_copilot_chat_id: "chat-1",
      proposed_workflow: null,
      auto_accept: false,
      chat_history: [
        {
          sender: "ai",
          content: "Connect",
          created_at: "2026-08-15T00:00:01Z",
          narrative_payload: {
            ...narrativePayload(false),
            connectionCards: [
              {
                integrationId: "outlook",
                integrationName: "Outlook",
                provider: "microsoft",
                scopeProfile: "outlook",
                requiredScopes: [],
                reconnectConnectionId: null,
              },
            ],
          },
        },
        {
          sender: "user",
          content: "moac_587307069786375772",
          created_at: "2026-08-15T00:00:02Z",
        },
        {
          sender: "user",
          content: "continue",
          created_at: "2026-08-15T00:00:03Z",
        },
      ],
    };
    await renderChat();
    expect(
      await screen.findByText("Selected \u2068Mail\u2069 (m***@example.com)"),
    ).toBeTruthy();
    expect(screen.queryByText("moac_587307069786375772")).toBeNull();
    // A one-word reply that is not a connection id keeps its own text.
    expect(screen.getByText("continue")).toBeTruthy();
  });

  it.each([false, true])(
    "preserves the question alongside a connection card (account question: %s)",
    async (accountQuestion) => {
      historyResponse.data = {
        workflow_copilot_chat_id: "chat-1",
        proposed_workflow: null,
        auto_accept: false,
        question_interactions: [
          {
            interaction_id: "range-question",
            turn_id: "turn-choice",
            tool_call_id: "ask-range",
            status: "pending",
            response: null,
            created_at: "2026-08-15T00:00:01Z",
            resolved_at: null,
            parts: [
              {
                part_id: "range",
                prompt: "Which range?",
                choices: [
                  { choice_id: "a", text: "Column A" },
                  { choice_id: "b", text: "Column B" },
                ],
              },
            ],
          },
        ],
        chat_history: [
          {
            sender: "ai",
            content: "Please choose",
            created_at: "2026-08-15T00:00:01Z",
            narrative_payload: {
              ...narrativePayload(accountQuestion),
              connectionCards: [
                {
                  integrationId: "google_sheets",
                  integrationName: "Google Sheets",
                  provider: "google",
                  scopeProfile: "google_sheets",
                  requiredScopes: [],
                  reconnectConnectionId: null,
                },
              ],
            },
          },
        ],
      };
      await renderChat();
      expect(screen.getByText("Connection card")).toBeTruthy();
      expect(screen.getByText("Which range?")).toBeTruthy();
      expect(
        screen.getByText(
          "Answer or skip the pending question before choosing an account.",
        ),
      ).toBeTruthy();
      expect(
        screen.getByRole<HTMLButtonElement>("button", {
          name: "Select notice account",
        }).disabled,
      ).toBe(true);
      if (accountQuestion) {
        expect(
          screen.getByRole("group", { name: "Connected accounts" }),
        ).toBeTruthy();
        expect(
          screen.getByRole<HTMLButtonElement>("button", {
            name: /Connection …goac_1/,
          }).disabled,
        ).toBe(true);
      }
    },
  );

  it("answers an in-turn account part inline with the picked connection id and shows it settled after reload", async () => {
    const interaction: QuestionInteraction = {
      interaction_id: "sheet-question",
      turn_id: "turn-choice",
      tool_call_id: "ask-sheet",
      status: "pending",
      response: null,
      created_at: "2026-08-15T00:00:01Z",
      resolved_at: null,
      parts: [
        { part_id: "sheet", prompt: "Which sheet?", choices: [] },
        {
          part_id: "account",
          prompt: "Which account?",
          choices: [],
          account_provider: "google",
          account_choices: choices,
        },
      ],
    };
    const answers = [
      { part_id: "sheet", text: "https://sheets.example.test/d/1" },
      { part_id: "account", choice_id: "goac_1" },
    ];
    const resolved: QuestionInteraction = {
      ...interaction,
      status: "resolved",
      resolved_at: "2026-08-15T00:00:02Z",
      response: { answers },
    };
    clientPost.mockImplementation((path: string) =>
      Promise.resolve(
        path === "/ember/question-response" ? { data: resolved } : {},
      ),
    );
    historyResponse.data = {
      workflow_copilot_chat_id: "chat-1",
      proposed_workflow: null,
      auto_accept: false,
      question_interactions: [interaction],
      pending_question_cancel_token: "stop",
      chat_history: [],
    } as typeof historyResponse.data;
    const view = await renderChat();
    const composer = screen.getByRole("textbox", { name: "Your response" });
    fireEvent.change(composer, {
      target: { value: "https://sheets.example.test/d/1" },
    });
    await act(async () =>
      fireEvent.click(screen.getByRole("button", { name: "Next" })),
    );
    expect(
      screen.getByRole("group", { name: "Connected Google accounts" }),
    ).toBeTruthy();
    const account = () =>
      screen.getByRole<HTMLButtonElement>("button", {
        name: /Connection …goac_1/,
      });
    await act(async () => fireEvent.click(account()));
    expect(account().disabled).toBe(false);
    expect(account().getAttribute("aria-pressed")).toBe("true");
    await act(async () => fireEvent.click(account()));
    expect(account().getAttribute("aria-pressed")).toBe("false");
    await act(async () => fireEvent.click(account()));
    await act(async () =>
      fireEvent.click(screen.getByRole("button", { name: "Submit" })),
    );
    await waitFor(() =>
      expect(clientPost).toHaveBeenCalledWith(
        "/ember/question-response",
        expect.objectContaining({ interaction_id: "sheet-question", answers }),
      ),
    );
    view.unmount();

    historyResponse.data = {
      ...historyResponse.data,
      question_interactions: [resolved],
    } as typeof historyResponse.data;
    await renderChat();
    await act(async () =>
      fireEvent.click(screen.getByRole("button", { name: /You answered/ })),
    );
    const record = screen.getByRole("group", { name: "Question record" });
    expect(
      record.querySelector('[data-selected="true"]')?.textContent,
    ).toContain("Selected: Google Sheets · Connection …goac_1");
    expect(record.querySelector('a[href="/integrations"]')).toBeNull();
  });

  it.each([false, true])(
    "preserves queued picker selection unless the user replaces its text (%s)",
    async (replaceText) => {
      const view = await renderChat();
      await finishChoiceAsk();
      view.rerender(
        chatElement({ requiresLiveBrowser: true, isLiveBrowserReady: false }),
      );
      await act(async () => {
        fireEvent.click(
          screen.getByRole("button", { name: /Connection …goac_1/ }),
        );
      });
      expect(postStreaming).toHaveBeenCalledTimes(1);
      if (replaceText) {
        // A picked account is not the user's words, so the composer says it will be replaced.
        expect(
          screen.getByPlaceholderText("Type to replace the queued message…"),
        ).toBeTruthy();
        await submit("Read a different sheet");
      }
      view.rerender(
        chatElement({
          requiresLiveBrowser: true,
          isLiveBrowserReady: true,
          liveBrowserSessionId: "pbs_ready",
        }),
      );
      await waitFor(() => expect(postStreaming).toHaveBeenCalledTimes(2));
      expect(streamCalls[1]?.body.message).toBe(
        replaceText ? "Read a different sheet" : "goac_1",
      );
      expect(streamCalls[1]?.body.selected_connected_account_id).toBe(
        replaceText ? null : "goac_1",
      );
      expect(streamCalls[1]?.body.mode).toBe("build");
      if (replaceText) expect(streamCalls[1]?.body.idempotency_key).toBeNull();
      else
        expect(streamCalls[1]?.body.idempotency_key).toMatch(
          /^connected-account:/,
        );
    },
  );

  it("docks an actionable choice above the composer and picks an active row by number", async () => {
    await renderChat();
    await finishChoiceAsk();
    const tray = screen.getByRole("group", {
      name: "Connected accounts",
    });
    expect(
      Boolean(
        screen
          .getByText("Ember needs an account")
          .compareDocumentPosition(tray) & Node.DOCUMENT_POSITION_FOLLOWING,
      ),
    ).toBe(true);
    expect(useEmberHeaderStore.getState().attention).toBe("account");

    // The first number is the first active row; the reconnect-only row above it has no key.
    await act(async () => {
      fireEvent.keyDown(tray, { key: "1" });
    });
    await waitFor(() => expect(postStreaming).toHaveBeenCalledTimes(2));
    expect(streamCalls[1]?.body.selected_connected_account_id).toBe("goac_1");
  });

  it.each([
    ["a lone Connected Gmail account", ["ngc_own"]],
    ["two accounts", ["ngc_own", "goac_1"]],
    ["a lone organization Google account", ["goac_1"]],
  ])(
    "asks with the picker for %s and sends nothing on its own",
    async (_, ids) => {
      const offered = ids.map((connection_id) => ({
        connection_id,
        name: "Connected Gmail",
        state: "active",
        email_address: `${connection_id}@example.test`,
      }));
      await renderChat();
      await finishChoiceAsk(offered);

      expect(
        screen.getByRole("group", { name: "Connected accounts" }),
      ).toBeTruthy();
      expect(screen.getByText(`${ids[0]}@example.test`)).toBeTruthy();
      expect(postStreaming).toHaveBeenCalledTimes(1);
    },
  );

  it("renders canonical rows and sends one exact active id despite a same-tick double click", async () => {
    await renderChat();
    await finishChoiceAsk();

    expect(screen.getByText("second@example.test")).toBeTruthy();
    expect(screen.getByText("Connection …goac_1")).toBeTruthy();
    const row = screen.getByRole<HTMLButtonElement>("button", {
      name: /Connection …goac_1/,
    });
    await act(async () => {
      fireEvent.click(row);
      fireEvent.click(row);
    });

    await waitFor(() => expect(postStreaming).toHaveBeenCalledTimes(2));
    expect(streamCalls[1]?.body.message).toBe("goac_1");
    expect(streamCalls[1]?.body.selected_connected_account_id).toBe("goac_1");
    expect(streamCalls[1]?.body.mode).toBe("build");
    expect(streamCalls[1]?.body.idempotency_key).toMatch(
      /^connected-account:turn-choice:goac_1:[0-9a-f-]{36}$/,
    );
    expect(screen.queryByText("goac_1")).toBeNull();
    expect(
      screen.getByText(
        "Selected \u2068Google Sheets\u2069 (Connection …goac_1)",
      ),
    ).toBeTruthy();
    expect(screen.getByText("Selected")).toBeTruthy();
  });

  it("does not latch the picker when attempt-key creation throws", async () => {
    await renderChat();
    await finishChoiceAsk();

    const randomUuid = vi
      .spyOn(crypto, "randomUUID")
      .mockImplementationOnce(() => {
        throw new Error("randomUUID unavailable");
      })
      .mockReturnValueOnce("00000000-0000-4000-8000-000000000001");
    const row = screen.getByRole<HTMLButtonElement>("button", {
      name: /Connection …goac_1/,
    });

    const preventExpectedError = (event: ErrorEvent) => event.preventDefault();
    window.addEventListener("error", preventExpectedError);
    fireEvent.click(row);
    window.removeEventListener("error", preventExpectedError);
    fireEvent.click(row);

    await waitFor(() => expect(postStreaming).toHaveBeenCalledTimes(2));
    expect(streamCalls[1]?.body.idempotency_key).toBe(
      "connected-account:turn-choice:goac_1:00000000-0000-4000-8000-000000000001",
    );
    randomUuid.mockRestore();
  });

  it("restores the picker after a transient selection send failure", async () => {
    await renderChat();
    await finishChoiceAsk();
    historyResponse.data = {
      workflow_copilot_chat_id: "chat-1",
      proposed_workflow: null,
      auto_accept: false,
      chat_history: [
        {
          sender: "ai",
          content: "Which account should I use?",
          created_at: "2026-08-15T00:00:01Z",
          narrative_payload: narrativePayload(),
          turn_outcome: {
            response_kind: "clarify",
            connected_account_choices: choices,
          },
        },
      ],
    };
    postStreaming.mockRejectedValueOnce(new Error("network dropped"));

    fireEvent.click(screen.getByRole("button", { name: /Connection …goac_1/ }));

    await waitFor(() => expect(postStreaming).toHaveBeenCalledTimes(2));
    await waitFor(() =>
      expect(
        screen.getByRole<HTMLButtonElement>("button", {
          name: /Connection …goac_1/,
        }).disabled,
      ).toBe(false),
    );
    expect(screen.queryByText("goac_1")).toBeNull();
  });

  it("uses a fresh attempt key when a choice is retried", async () => {
    historyResponse.data = {
      workflow_copilot_chat_id: "chat-1",
      proposed_workflow: null,
      auto_accept: false,
      chat_history: [
        {
          sender: "ai",
          content: "The turn was interrupted. Please try again.",
          created_at: "2026-08-15T00:00:03Z",
          narrative_payload: narrativePayload(false),
          turn_outcome: {
            response_kind: "recover",
            connected_account_choices: choices,
          },
        },
      ],
    };

    await renderChat();
    const row = screen.getByRole<HTMLButtonElement>("button", {
      name: /Connection …goac_1/,
    });
    fireEvent.click(row);
    await waitFor(() => expect(postStreaming).toHaveBeenCalledTimes(1));
    const firstKey = streamCalls[0]?.body.idempotency_key;
    await act(async () => {
      streamCalls[0]!.onMessage({
        type: "response",
        workflow_copilot_chat_id: "chat-1",
        message: "Please choose an account again.",
        updated_workflow: null,
        response_time: "2026-08-15T00:00:04Z",
        proposal_disposition: "no_proposal",
        narrative_payload: narrativePayload(false),
      });
      streamCalls[0]!.resolve();
    });

    cleanup();
    streamCalls.length = 0;
    postStreaming.mockClear();
    await renderChat();

    fireEvent.click(screen.getByRole("button", { name: /Connection …goac_1/ }));
    await waitFor(() => expect(postStreaming).toHaveBeenCalledTimes(1));
    const secondKey = streamCalls[0]?.body.idempotency_key;

    expect(streamCalls[0]?.body.mode).toBe("build");
    expect(firstKey).toMatch(
      /^connected-account:turn-choice:goac_1:[0-9a-f-]{36}$/,
    );
    expect(secondKey).toMatch(
      /^connected-account:turn-choice:goac_1:[0-9a-f-]{36}$/,
    );
    expect(secondKey).not.toBe(firstKey);
    await act(async () => streamCalls[0]!.resolve());
  });

  it("routes an inactive account to reconnect instead of sending it as a choice", async () => {
    await renderChat();
    await finishChoiceAsk();

    const reconnect = screen.getByRole<HTMLAnchorElement>("link", {
      name: /second@example.test.*Reconnect/i,
    });
    expect(reconnect.getAttribute("href")).toBe("/integrations");
    fireEvent.click(reconnect);

    expect(postStreaming).toHaveBeenCalledTimes(1);
  });

  it("hydrates choices from TurnOutcome and marks only an adjacent exact id selected", async () => {
    historyResponse.data = {
      workflow_copilot_chat_id: "chat-1",
      proposed_workflow: null,
      auto_accept: false,
      chat_history: [
        {
          sender: "ai",
          content: "Which account should I use?",
          created_at: "2026-08-15T00:00:01Z",
          narrative_payload: narrativePayload(false),
          turn_outcome: {
            response_kind: "clarify",
            connected_account_choices: choices,
          },
        },
        {
          sender: "user",
          content: "goac_1",
          created_at: "2026-08-15T00:00:02Z",
        },
      ],
    };

    await renderChat();

    expect(screen.getByText("Choose an account")).toBeTruthy();
    expect(screen.getAllByText("Google Sheets")).toHaveLength(2);
    expect(screen.getByText("Selected")).toBeTruthy();
    expect(
      screen.getByRole<HTMLButtonElement>("button", {
        name: /Connection …goac_1.*Selected/,
      }).disabled,
    ).toBe(true);
  });

  it("keeps payload choices when an older backend omits them from TurnOutcome", async () => {
    historyResponse.data = {
      workflow_copilot_chat_id: "chat-1",
      proposed_workflow: null,
      auto_accept: false,
      chat_history: [
        {
          sender: "ai",
          content: "Which account should I use?",
          created_at: "2026-08-15T00:00:01Z",
          narrative_payload: narrativePayload(),
          turn_outcome: { response_kind: "clarify" },
        },
      ],
    };

    await renderChat();

    expect(screen.getAllByText("Google Sheets")).toHaveLength(2);
    expect(screen.getByText("second@example.test")).toBeTruthy();
    expect(screen.getByText("Connection …goac_1")).toBeTruthy();
  });

  it("renders a fresh picker on a recovered selection outcome", async () => {
    historyResponse.data = {
      workflow_copilot_chat_id: "chat-1",
      proposed_workflow: null,
      auto_accept: false,
      chat_history: [
        {
          sender: "ai",
          content: "Which account should I use?",
          created_at: "2026-08-15T00:00:01Z",
          narrative_payload: narrativePayload(),
          turn_outcome: {
            response_kind: "clarify",
            connected_account_choices: choices,
          },
        },
        {
          sender: "user",
          content: "goac_1",
          created_at: "2026-08-15T00:00:02Z",
        },
        {
          sender: "ai",
          content: "The turn was interrupted. Please try again.",
          created_at: "2026-08-15T00:00:03Z",
          narrative_payload: narrativePayload(false),
          turn_outcome: {
            response_kind: "recover",
            connected_account_choices: choices,
          },
        },
      ],
    };

    await renderChat();

    const retry = screen.getAllByRole<HTMLButtonElement>("button", {
      name: /Connection …goac_1/,
    });
    expect(retry[retry.length - 1]?.disabled).toBe(false);
    expect(screen.queryByText("goac_1")).toBeNull();
  });

  it("does not infer a selection from free text and keeps stale rows disabled", async () => {
    historyResponse.data = {
      workflow_copilot_chat_id: "chat-1",
      proposed_workflow: null,
      auto_accept: false,
      chat_history: [
        {
          sender: "ai",
          content: "Which account should I use?",
          created_at: "2026-08-15T00:00:01Z",
          narrative_payload: narrativePayload(),
        },
        {
          sender: "user",
          content: "use the first account",
          created_at: "2026-08-15T00:00:02Z",
        },
      ],
    };

    await renderChat();

    expect(screen.queryByText("Selected")).toBeNull();
    expect(
      screen.getByRole<HTMLButtonElement>("button", {
        name: /Connection …goac_1/,
      }).disabled,
    ).toBe(true);
  });

  it("keeps the prior picker disabled after a prose turn settles without a response", async () => {
    await renderChat();
    await finishChoiceAsk();

    await submit("use the first account");
    await waitFor(() => expect(postStreaming).toHaveBeenCalledTimes(2));
    await act(async () => streamCalls[1]!.resolve());

    expect(screen.queryByText("Selected")).toBeNull();
    expect(
      screen.getByRole<HTMLButtonElement>("button", {
        name: /Connection …goac_1/,
      }).disabled,
    ).toBe(true);
  });

  it("preserves ordinary free-text sends when no structured choices exist", async () => {
    await renderChat();
    await submit("ordinary free text");

    await waitFor(() => expect(postStreaming).toHaveBeenCalledTimes(1));
    expect(streamCalls[0]?.body.message).toBe("ordinary free text");
    expect(screen.queryByLabelText("Connected accounts")).toBeNull();
  });

  // A run_lifecycle / status_notice row is synthetic — never an answer. When one
  // trails the account-choice ask, raw messages[index + 1] read it as the user's
  // pick, disabling the still-live picker and pointing the receipt at a line no
  // user wrote. The account card must derive adjacency from the same
  // lifecycle-aware seam the parts card uses.
  it("keeps the account picker live across a trailing run_lifecycle row and still reads the receipt from the real selection", async () => {
    historyResponse.data = {
      workflow_copilot_chat_id: "chat-1",
      proposed_workflow: null,
      auto_accept: false,
      chat_history: [
        {
          sender: "ai",
          content: "Which account should I use?",
          created_at: "2026-08-15T00:00:01Z",
          narrative_payload: narrativePayload(false),
          turn_outcome: {
            response_kind: "clarify",
            connected_account_choices: choices,
          },
        },
      ],
    };
    // A docked chat focused on a live run appends a synthetic run_lifecycle row
    // right after the ask via useRunLifecycleAnnouncements.
    workflowRunQueryMock.mockReturnValue({
      data: {
        workflow_run_id: "wr_1",
        status: Status.Running,
        created_at: "2026-08-15T00:00:00Z",
        started_at: null,
        finished_at: null,
        outputs: null,
        failure_reason: null,
      },
    });
    const portalTarget = document.createElement("div");
    document.body.appendChild(portalTarget);
    render(
      <FeatureFlagContext.Provider value={() => false}>
        <EmberChat docked portalTarget={portalTarget} workflowRunId="wr_1" />
      </FeatureFlagContext.Provider>,
    );

    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: /Connection …goac_1/ }),
      ).toBeTruthy(),
    );
    await waitFor(() =>
      expect(screen.getByText("Run started — watching it now.")).toBeTruthy(),
    );

    const row = screen.getByRole<HTMLButtonElement>("button", {
      name: /Connection …goac_1/,
    });
    expect(row.disabled).toBe(false);

    fireEvent.click(row);
    await waitFor(() => expect(postStreaming).toHaveBeenCalledTimes(1));
    expect(streamCalls[0]?.body.message).toBe("goac_1");
    await waitFor(() => expect(screen.getByText("Selected")).toBeTruthy());
    // The selection bubble sits after the synthetic row, so its friendly receipt
    // must resolve across it — the transcript must never expose the raw id.
    await waitFor(() =>
      expect(
        screen.getByText(
          "Selected \u2068Google Sheets\u2069 (Connection …goac_1)",
        ),
      ).toBeTruthy(),
    );
    expect(screen.queryByText("goac_1")).toBeNull();
  });
});

describe("EmberChat unavailable agent notice", () => {
  it("links to the agents list from the typed facts", async () => {
    historyResponse.data = {
      workflow_copilot_chat_id: "chat-1",
      proposed_workflow: null,
      auto_accept: false,
      chat_history: [
        {
          sender: "ai",
          content: "I could not save the change.",
          created_at: "2026-08-15T00:00:01Z",
          narrative_payload: {
            ...narrativePayload(false),
            canonicalWorkflowUnavailable: {
              workflow_permanent_id: "wpid_bound",
              candidate_published: false,
              test_started: false,
            },
          },
        },
      ],
    };
    render(<MemoryRouter>{chatElement()}</MemoryRouter>);
    await act(async () => {});
    const requestsBefore = postStreaming.mock.calls.length;
    const link = await screen.findByRole("link", { name: "Open Agents" });
    expect(link.getAttribute("href")).toBe("/agents");
    fireEvent.click(link);
    expect(postStreaming.mock.calls.length).toBe(requestsBefore);
  });
});
