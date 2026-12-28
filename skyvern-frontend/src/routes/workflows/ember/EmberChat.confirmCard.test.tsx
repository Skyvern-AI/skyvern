import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { FeatureFlagContext } from "@/hooks/useFeatureFlag";

type StreamBody = {
  message: string;
  mode: string | null;
  code_block: boolean | null;
};
type StreamCall = {
  body: StreamBody;
  onMessage: (payload: unknown) => boolean;
  resolve: () => void;
  reject: (error: unknown) => void;
};

const { streamCalls, postStreaming, cancelPost, historyResponse } = vi.hoisted(
  () => {
    const calls: StreamCall[] = [];
    const post = vi.fn().mockResolvedValue({});
    const streaming = vi.fn(
      (
        _path: string,
        body: StreamBody,
        onMessage: (payload: unknown) => boolean,
      ) =>
        new Promise<void>((resolve, reject) => {
          calls.push({ body, onMessage, resolve, reject });
        }),
    );
    const history = {
      data: {
        workflow_copilot_chat_id: null as string | null,
        chat_history: [] as unknown[],
        proposed_workflow: null as Record<string, unknown> | null,
        auto_accept: false,
      },
    };
    return {
      streamCalls: calls,
      postStreaming: streaming,
      cancelPost: post,
      historyResponse: history,
    };
  },
);

vi.mock("@/api/sse", () => ({
  getSseClient: vi.fn().mockResolvedValue({ postStreaming }),
}));

const copyApi = vi.hoisted(() => ({
  source: null as unknown,
  reply: (() => Promise.resolve({})) as () => Promise<unknown>,
  sent: [] as { path: string; body: Record<string, unknown> }[],
  opened: [] as unknown[],
  toasts: [] as unknown[],
}));

vi.mock("@/api/AxiosClient", () => ({
  getClient: vi.fn().mockResolvedValue({
    get: vi.fn((path: string) =>
      Promise.resolve(
        path === "/workflows/wpid_src"
          ? { data: copyApi.source }
          : historyResponse,
      ),
    ),
    post: (path: string, body: Record<string, unknown>) => {
      if (body?.interaction_id !== "copy_card") return cancelPost(path, body);
      copyApi.sent.push({ path, body });
      return copyApi.reply();
    },
  }),
}));

vi.mock("@/hooks/useCredentialGetter", () => ({
  useCredentialGetter: () => null,
}));

vi.mock("@/components/ui/use-toast", () => ({
  toast: (message: unknown) => copyApi.toasts.push(message),
}));

vi.mock("react-router-dom", async (importOriginal) => {
  const actual = await importOriginal<typeof import("react-router-dom")>();
  return {
    ...actual,
    useParams: () => ({
      workflowPermanentId: "wpid_1",
      workflowRunId: undefined,
    }),
    useSearchParams: () => [new URLSearchParams(), vi.fn()],
    useNavigate: () => (path: unknown) => copyApi.opened.push(path),
    useLocation: () => ({
      pathname: "/",
      search: "",
      hash: "",
      state: null,
      key: "default",
    }),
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
  useWorkflowRunQuery: () => ({ data: undefined }),
}));

import { EmberChat, canonicalRecoveriesByWorkflow } from "./EmberChat";

async function renderChat() {
  const view = render(
    <QueryClientProvider client={new QueryClient()}>
      <FeatureFlagContext.Provider value={() => false}>
        <EmberChat />
      </FeatureFlagContext.Provider>
    </QueryClientProvider>,
  );
  await waitFor(() => expect(screen.getByRole("textbox")).toBeTruthy());
  return view;
}

function textarea(): HTMLTextAreaElement {
  return screen.getByRole("textbox") as HTMLTextAreaElement;
}

async function submit(value: string) {
  fireEvent.change(textarea(), { target: { value } });
  await act(async () => {
    fireEvent.keyDown(textarea(), { key: "Enter" });
  });
}

const CONFIRM_NOTE =
  "(Note: Diagnosing a failed run doesn't edit the workflow on its own — confirm and I'll apply the change.)";

const terminalResponse = (message: string) => ({
  type: "response" as const,
  workflow_copilot_chat_id: "chat-1",
  message,
  updated_workflow: null,
  response_time: "2026-05-25T00:00:05Z",
  proposal_disposition: "no_proposal" as const,
});

function diagnoseNarrativePayload(message: string) {
  return {
    turnId: "turn-1",
    turnIndex: 0,
    mode: "diagnose",
    designStarted: false,
    designEnded: true,
    draft: null,
    blocks: [],
    terminal: "response" as const,
    terminalMessage: message,
    narrativeSummary: message,
    priorBlockCount: null,
    designActivity: [],
    startedAt: null,
    endedAt: null,
  };
}

beforeEach(() => {
  HTMLElement.prototype.scrollIntoView = vi.fn();
  HTMLElement.prototype.scrollTo = vi.fn();
  streamCalls.length = 0;
  postStreaming.mockClear();
  cancelPost.mockClear();
  historyResponse.data = {
    workflow_copilot_chat_id: null,
    chat_history: [],
    proposed_workflow: null,
    auto_accept: false,
  };
});

afterEach(() => {
  cleanup();
  canonicalRecoveriesByWorkflow.clear();
});

async function sendConfirmNote() {
  await submit("fix the failed run");
  await waitFor(() => expect(postStreaming).toHaveBeenCalledTimes(1));
  await act(async () => {
    streamCalls[0]!.onMessage({
      ...terminalResponse(CONFIRM_NOTE),
      narrative_payload: diagnoseNarrativePayload(CONFIRM_NOTE),
    });
    streamCalls[0]!.resolve();
  });
}

describe("EmberChat — Confirm chip (SKY-12137)", () => {
  it("renders Confirm + Tell it what to change instead when the turn asks for a typed confirmation", async () => {
    await renderChat();
    await sendConfirmNote();

    expect(screen.getByRole("button", { name: "Confirm" })).toBeTruthy();
    expect(
      screen.getByRole("button", { name: "Tell it what to change instead" }),
    ).toBeTruthy();
  });

  it("sends 'Confirmed.' as a real turn when Confirm is clicked", async () => {
    await renderChat();
    await sendConfirmNote();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    });

    await waitFor(() => expect(postStreaming).toHaveBeenCalledTimes(2));
    expect(streamCalls[1]?.body.message).toBe("Confirmed.");
  });

  it("focuses the composer instead of sending when 'Tell it what to change instead' is clicked", async () => {
    await renderChat();
    await sendConfirmNote();

    await act(async () => {
      fireEvent.click(
        screen.getByRole("button", { name: "Tell it what to change instead" }),
      );
    });

    expect(postStreaming).toHaveBeenCalledTimes(1);
    expect(document.activeElement).toBe(textarea());
  });

  it("does not render for an ordinary QA turn with no confirm-request phrasing", async () => {
    await renderChat();
    await submit("what does this workflow do?");
    await waitFor(() => expect(postStreaming).toHaveBeenCalledTimes(1));
    const plainAnswer = "It scrapes Hacker News for the top stories.";
    await act(async () => {
      streamCalls[0]!.onMessage({
        ...terminalResponse(plainAnswer),
        narrative_payload: diagnoseNarrativePayload(plainAnswer),
      });
      streamCalls[0]!.resolve();
    });

    expect(screen.queryByRole("button", { name: "Confirm" })).toBeNull();
  });
});

const copyReview = {
  workflow_permanent_id: "wpid_src",
  workflow_id: "w_src",
  version: 3,
  workflow_title: "Invoice pull",
  modified_at: "2026-01-01T00:00:00Z",
};
const copyCard = {
  interaction_id: "copy_card",
  turn_id: "turn-1",
  tool_call_id: "call-1",
  parts: [],
  status: "pending",
  created_at: "2026-01-01T00:00:00Z",
  workflow_copy_review: copyReview,
};
const answeredCopy = (result: Record<string, unknown>) => ({
  data: {
    ...copyCard,
    status: "resolved",
    response: { answers: [], text: null, skipped: false },
    workflow_copy_review: { ...copyReview, ...result },
  },
});
const approvedCopy = (result: Record<string, unknown>) =>
  answeredCopy({ ...result, decision: { approved: true, credential_ids: [] } });

describe("EmberChat: agent copy card", () => {
  beforeEach(() => {
    copyApi.sent.length = 0;
    copyApi.opened.length = 0;
    copyApi.toasts.length = 0;
    copyApi.source = {
      ...copyReview,
      title: "Invoice pull",
      extra_http_headers: { "X-Secret": "***" },
      workflow_definition: { version: 2, blocks: [], parameters: [] },
    };
  });

  async function showCopyCard() {
    await renderChat();
    await submit("make a copy of Invoice pull");
    await waitFor(() => expect(streamCalls.length).toBe(1));
    await act(async () => {
      streamCalls[0]!.onMessage({
        type: "question_required",
        turn_id: "turn-1",
        ember_chat_id: "chat-1",
        workflow_copilot_chat_id: "chat-1",
        cancel_token: "stop",
        interactions: [copyCard],
      });
    });
    return screen.findByRole("button", { name: "Make a copy" });
  }

  it.each([
    ["during the turn", false],
    ["after the turn has ended", true],
  ])(
    "sends one approval with the duplicated agent and opens it once its save is reported %s",
    async (_when, turnEnded) => {
      let saved!: (value: unknown) => void;
      copyApi.reply = () => new Promise((resolve) => (saved = resolve));
      const button = await showCopyCard();
      act(() => {
        fireEvent.click(button);
        fireEvent.click(button);
      });
      await waitFor(() => expect(copyApi.sent.length).toBe(1));
      expect(copyApi.opened).toEqual([]);
      if (turnEnded)
        await act(async () => {
          streamCalls[0]!.onMessage(terminalResponse("Created a copy."));
          streamCalls[0]!.resolve();
        });
      await act(async () =>
        saved(approvedCopy({ copy_workflow_permanent_id: "wpid_new" })),
      );

      await waitFor(() => expect(copyApi.opened.length).toBe(1));
      expect(copyApi.opened[0]).toContain("wpid_new");
      expect(copyApi.sent.map(({ path }) => path)).toEqual([
        "/ember/workflow-copy",
      ]);
      const definition = copyApi.sent[0]!.body.yaml_definition;
      expect(definition).toContain("Copy of Invoice pull");
      expect(definition).not.toContain("***");
      expect(JSON.stringify(copyApi.toasts)).toContain("X-Secret");
    },
  );

  it.each([
    [
      "the save is refused",
      () => Promise.resolve(approvedCopy({ failure: "Unknown block type" })),
      "Unknown block type",
    ],
    [
      "the source changed",
      () =>
        Promise.reject(
          Object.assign(new Error("Conflict"), {
            isAxiosError: true,
            response: { status: 409, data: { detail: "This agent changed" } },
          }),
        ),
      "This agent changed",
    ],
  ])("opens nothing and says why when %s", async (_case, reply, reason) => {
    copyApi.reply = reply;
    const button = await showCopyCard();
    await act(async () => {
      fireEvent.click(button);
    });

    await waitFor(() => expect(copyApi.toasts.length).toBe(1));
    expect(JSON.stringify(copyApi.toasts)).toContain(reason);
    expect(copyApi.opened).toEqual([]);
  });

  it("sends no copy when the user declines", async () => {
    copyApi.reply = () => Promise.resolve(answeredCopy({}));
    await showCopyCard();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Don't copy" }));
    });

    await waitFor(() => expect(copyApi.sent.length).toBe(1));
    expect(copyApi.sent[0]).toMatchObject({
      path: "/ember/question-response",
      body: { skipped: true },
    });
    expect(copyApi.opened).toEqual([]);
  });
});
