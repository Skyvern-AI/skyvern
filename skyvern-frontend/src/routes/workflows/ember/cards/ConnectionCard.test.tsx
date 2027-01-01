import { useConnectedAccountStore } from "@/components/google-account/connectedAccountStore";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { GoogleOAuthCredential } from "@/api/types";
import { broadcastMicrosoftPopupResult } from "@/hooks/useMicrosoftConnectInPlace";
import { type PageSlots, PageSlotsProvider } from "@/store/PageSlots";

import type { ConnectionCard as ConnectionCardData } from "../narrativeState";

import { ConnectionCard } from "./ConnectionCard";
import { googleConnectionOutcome } from "./googleConnectionOutcome";

const {
  messages,
  googleCredentials,
  microsoftCredentials,
  microsoftListResponse,
  startAuthorize,
  googleReload,
} = vi.hoisted(() => ({
  messages: [] as unknown[],
  googleCredentials: { current: [] as Partial<GoogleOAuthCredential>[] },
  googleReload: { next: null as "error" | "replaced" | "cancelled" | null },
  microsoftCredentials: { current: [] as Record<string, unknown>[] },
  microsoftListResponse: { current: new Promise<unknown>(() => {}) },
  startAuthorize: vi.fn(),
}));

vi.mock("@/components/ui/use-toast", () => {
  const toast = (message: unknown) => messages.push(message);
  return { useToast: () => ({ toast }), toast };
});

vi.mock("@/api/AxiosClient", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  getClient: async () => ({ get: () => microsoftListResponse.current }),
}));

vi.mock("@/hooks/useGoogleOAuthCredentials", async (importOriginal) => ({
  ...(await importOriginal()),
  useGoogleOAuthCredentials: () => ({
    credentials: googleCredentials.current,
    isLoading: false,
    refetchCredentials: async () => {
      const { next } = googleReload;
      googleReload.next = null;
      if (next === "cancelled")
        return { data: undefined, isError: false, fetchStatus: "idle" };
      return {
        data: {
          credentials: next ? [] : googleCredentials.current,
          gmailOrganizeAvailable: true,
        },
        isError: next === "error",
        fetchStatus: next === "replaced" ? "fetching" : "idle",
      };
    },
    startAuthorize,
  }),
}));

vi.mock("@/hooks/useCurrentOrgId", () => ({ useCurrentOrgId: () => "o_1" }));

vi.mock("@/hooks/useMicrosoftOAuthCredentials", async (importOriginal) => ({
  ...(await importOriginal()),
  useMicrosoftOAuthCredentials: () => ({
    credentials: microsoftCredentials.current,
    isLoading: false,
    startAuthorize,
  }),
}));

vi.mock("@/routes/integrations/googleOAuth", async (importOriginal) => ({
  ...(await importOriginal()),
  storeGoogleOAuthIntegrationIdForState: vi.fn(),
}));

const SHEETS = "https://www.googleapis.com/auth/spreadsheets";
const GMAIL = "https://www.googleapis.com/auth/gmail.readonly";

// Server stamps carry no zone; the card parses them as UTC.
const POSTED_AT = "2026-01-02T00:00:00";

const row = (
  id: string,
  scopes: string[],
  state = "active",
  createdAt = "2026-01-01T00:00:00",
): GoogleOAuthCredential => ({
  id,
  organization_id: "o_1",
  credential_name: id,
  state,
  scopes_granted: scopes,
  created_at: createdAt,
  modified_at: createdAt,
});

const GMAIL_CARD: ConnectionCardData = {
  integrationId: "gmail",
  integrationName: "Gmail",
  provider: "google",
  scopeProfile: "gmail",
  requiredScopes: [GMAIL],
  reconnectConnectionId: null,
};

const SHEETS_CARD: ConnectionCardData = {
  integrationId: "google_sheets",
  integrationName: "Google Sheets",
  provider: "google",
  scopeProfile: "google_sheets",
  requiredScopes: [SHEETS],
  reconnectConnectionId: null,
};

function stubPopup(credentialId = "goac_new") {
  const popup = {
    location: { assign: vi.fn() },
    close: vi.fn(),
    closed: false,
    opener: window as Window | null,
    sessionStorage: { setItem: vi.fn() },
  };
  const open = vi
    .spyOn(window, "open")
    .mockReturnValue(popup as unknown as Window);
  startAuthorize.mockResolvedValue({
    authorize_url: "https://accounts.google.com/oauth",
    state: "attempt",
    credential_id: credentialId,
  });
  return { popup, open };
}

afterEach(() => {
  useConnectedAccountStore.getState().close();
  messages.length = 0;
  googleCredentials.current = [];
  googleReload.next = null;
  microsoftCredentials.current = [];
  startAuthorize.mockReset();
  sessionStorage.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("googleConnectionOutcome", () => {
  const gmailOnly = row("goac_gmail", [GMAIL]);
  const fresh = { credentialId: "goac_new", reconnect: false };
  const reconnect = { credentialId: "goac_gmail", reconnect: true };

  it.each([
    [
      "a new account with the scopes",
      [gmailOnly],
      [gmailOnly, row("goac_new", [SHEETS])],
      fresh,
      { kind: "connected", connectionId: "goac_new" },
    ],
    [
      "new scopes on the reconnected account, which keeps its id",
      [gmailOnly],
      [row("goac_gmail", [GMAIL, SHEETS])],
      reconnect,
      { kind: "connected", connectionId: "goac_gmail" },
    ],
    [
      "a new account missing a required scope",
      [gmailOnly],
      [gmailOnly, row("goac_new", [GMAIL])],
      fresh,
      { kind: "partial", connectionId: "goac_new" },
    ],
    [
      "a reconnected account that changed but still misses a scope",
      [row("goac_gmail", [GMAIL], "error")],
      [gmailOnly],
      reconnect,
      { kind: "partial", connectionId: "goac_gmail" },
    ],
    [
      "a reconnect closed with nothing changed",
      [gmailOnly],
      [gmailOnly],
      reconnect,
      { kind: "not_completed" },
    ],
    // The list was still loading or had failed at the click, so an existing account is missing from the snapshot.
    [
      "an existing account absent from an empty snapshot",
      [],
      [row("goac_old", [SHEETS])],
      fresh,
      { kind: "not_completed" },
    ],
    [
      "another account added while the popup was open",
      [gmailOnly],
      [gmailOnly, row("goac_other", [SHEETS])],
      fresh,
      { kind: "not_completed" },
    ],
    [
      "a reconnected account that was not loaded at the click",
      [],
      [row("goac_gmail", [GMAIL, SHEETS])],
      reconnect,
      { kind: "not_completed" },
    ],
    [
      "an attempt the server did not identify",
      [],
      [row("goac_new", [SHEETS])],
      null,
      { kind: "unattributed" },
    ],
  ])("settles %s", (_, before, after, attempt, expected) => {
    expect(googleConnectionOutcome(before, after, attempt, [SHEETS])).toEqual(
      expected,
    );
  });
});

describe("ConnectionCard", () => {
  it("confirms before setting an account on a connection with none recorded", async () => {
    googleCredentials.current = [
      {
        id: "goac_error",
        state: "error",
        credential_name: "Work Sheets",
        scopes_granted: [],
        account_recorded: false,
      },
    ];
    const popup = {
      location: { assign: vi.fn() },
      close: vi.fn(),
      closed: false,
      opener: window as Window | null,
      sessionStorage: { setItem: vi.fn() },
    };
    const open = vi
      .spyOn(window, "open")
      .mockReturnValue(popup as unknown as Window);
    startAuthorize.mockResolvedValue({
      authorize_url: "https://accounts.google.com/oauth",
      state: "set-account",
    });
    render(
      <ConnectionCard
        card={{
          integrationId: "google_sheets",
          integrationName: "Google Sheets",
          provider: "google",
          scopeProfile: "google_sheets",
          requiredScopes: [SHEETS],
          reconnectConnectionId: "goac_error",
        }}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Reconnect" }));
    expect(open).not.toHaveBeenCalled();
    expect(startAuthorize).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));

    await waitFor(() =>
      expect(startAuthorize).toHaveBeenCalledWith(
        expect.objectContaining({
          credential_id: "goac_error",
          scope_profile: "google_sheets",
          set_account: true,
        }),
      ),
    );
    open.mockRestore();
  });

  it("settles on Connected once the reconnected account has the scopes", () => {
    googleCredentials.current = [
      {
        ...row("goac_work", [GMAIL, SHEETS]),
        credential_name: "Work",
        email_address: "work@example.com",
      },
    ];
    render(
      <ConnectionCard
        card={{
          integrationId: "google_sheets",
          integrationName: "Google Sheets",
          provider: "google",
          scopeProfile: "google_sheets",
          requiredScopes: [SHEETS],
          reconnectConnectionId: "goac_work",
        }}
      />,
    );

    expect(screen.getByText("Connected")).toBeTruthy();
    expect(screen.getAllByText("Work")).toHaveLength(2);
    const addresses = screen.getAllByText("work@example.com");
    expect(addresses).toHaveLength(2);
    for (const address of addresses)
      expect(address.hasAttribute("data-private")).toBe(true);
    expect(screen.queryByRole("button", { name: /^(Re)?connect/ })).toBeNull();
  });

  it.each([
    [
      "a popup closed with no change, with no guessed cause",
      () => stubPopup().popup,
      "The connection was not completed.",
      "Try again",
    ],
    [
      "a blocked popup",
      () => {
        vi.spyOn(window, "open").mockReturnValue(null);
        return null;
      },
      "Your browser blocked the sign-in window. Allow pop-ups for this site, then try again.",
      "Connect again",
    ],
  ])("keeps %s across a reload", async (_, openPopup, message, retryLabel) => {
    const popup = openPopup();
    const { unmount } = render(
      <ConnectionCard card={SHEETS_CARD} turnId="t1" postedAt={POSTED_AT} />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Connect" }));
    if (popup) {
      await screen.findByRole("button", { name: "Waiting for sign-in…" });
      popup.closed = true;
    }
    const alert = await screen.findByRole("alert", {}, { timeout: 2000 });
    expect(alert.textContent).toBe(message);
    expect(screen.getByRole("button", { name: retryLabel })).toBeTruthy();

    unmount();
    render(
      <ConnectionCard card={SHEETS_CARD} turnId="t1" postedAt={POSTED_AT} />,
    );
    expect(screen.getByRole("alert").textContent).toBe(message);
  });

  it.each([
    ["the shared account its own sign-in created", [], "goac_new", "shared"],
    ["the account that only a later reload shows", [], "goac_new", "late"],
    ["the account after a replaced reload", [], "goac_new", "replaced"],
    ["the account after a cancelled first load", [], "goac_new", "cancelled"],
    ["the account made in a personal workspace", [], "goac_new", "workspace"],
    ["the personal account its own sign-in created", [], "goac_new", "owner"],
    // Connect stays enabled while the list loads, so the click-time snapshot can be empty.
    ["no existing account when the snapshot was empty", [], null, null],
    ["no account another sign-in added meanwhile", ["goac_other"], null, null],
  ])("sends %s as the pick", async (_, addedMeanwhile, picked, access) => {
    const { popup } = stubPopup("goac_new");
    const onSelect = vi.fn();
    const slots: PageSlots =
      access === "workspace"
        ? {
            permissions: {
              status: "unavailable",
              personalWorkspaceOwner: true,
            },
          }
        : {};
    render(
      <PageSlotsProvider value={slots}>
        <ConnectionCard
          card={SHEETS_CARD}
          turnId="t1"
          postedAt={POSTED_AT}
          onSelect={onSelect}
        />
      </PageSlotsProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: "Connect" }));
    await screen.findByRole("button", { name: "Waiting for sign-in…" });
    googleCredentials.current = [
      row("goac_old", [SHEETS]),
      ...addedMeanwhile.map((id) =>
        row(id, [SHEETS], "active", "2026-01-02T00:05:00"),
      ),
      ...(picked
        ? [
            {
              ...row(picked, [SHEETS], "active", "2026-01-02T00:05:00"),
              is_shared: access !== "owner",
            },
          ]
        : []),
    ];
    if (access === "late") googleReload.next = "error";
    if (access === "replaced" || access === "cancelled")
      googleReload.next = access;
    popup.closed = true;

    await waitFor(
      () => {
        expect(
          screen.queryByRole("button", { name: "Waiting for sign-in…" }),
        ).toBeNull();
        // The card's own list can show the account before the reload that decides.
        expect(useConnectedAccountStore.getState().openId).toBe(picked ?? null);
      },
      // Only a reload that failed waits two seconds before the next one.
      { timeout: access === "late" ? 4000 : 2000 },
    );
    expect(onSelect.mock.calls).toEqual(picked ? [[picked]] : []);
    expect(messages).toEqual([]);
  });

  it("keeps a partial grant visible across a reload and reconnects the partly granted account", async () => {
    const { popup } = stubPopup();
    const { unmount } = render(
      <ConnectionCard card={SHEETS_CARD} turnId="t1" postedAt={POSTED_AT} />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Connect" }));
    await screen.findByRole("button", { name: "Waiting for sign-in…" });
    googleCredentials.current = [
      {
        ...row("goac_new", [GMAIL], "active", "2026-01-02T00:05:00"),
        credential_name: "Work",
        is_shared: true,
      },
    ];
    popup.closed = true;

    const alert = await screen.findByRole("alert", {}, { timeout: 2000 });
    expect(alert.textContent).toContain(
      "Work was connected without the Google Sheets permission",
    );
    expect(useConnectedAccountStore.getState().openId).toBe("goac_new");
    unmount();
    render(
      <ConnectionCard card={SHEETS_CARD} turnId="t1" postedAt={POSTED_AT} />,
    );
    expect(screen.getByRole("alert").textContent).toContain(
      "Work was connected without the Google Sheets permission",
    );
    fireEvent.click(screen.getByRole("button", { name: "Reconnect" }));
    await waitFor(() =>
      expect(startAuthorize).toHaveBeenCalledWith(
        expect.objectContaining({
          credential_id: "goac_new",
          scope_profile: "google_sheets",
        }),
      ),
    );
  });

  it("drops a partly granted account that can no longer be reconnected and offers a fresh connect", async () => {
    stubPopup();
    startAuthorize.mockRejectedValue({ response: { status: 404 } });
    sessionStorage.setItem(
      `skyvern-ember-connection-outcome:t1:google_sheets:new`,
      JSON.stringify({ attempt: "partial", partialConnectionId: "goac_gone" }),
    );
    render(
      <ConnectionCard card={SHEETS_CARD} turnId="t1" postedAt={POSTED_AT} />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Reconnect" }));

    await screen.findByRole("button", { name: "Connect" });
    expect(screen.queryByRole("alert")).toBeNull();
    expect(
      sessionStorage.getItem(
        `skyvern-ember-connection-outcome:t1:google_sheets:new`,
      ),
    ).toBeNull();
  });

  it("offers a choice for an account from before the card, and shows one made after it as Connected but unpicked", () => {
    const onSelect = vi.fn();
    googleCredentials.current = [row("goac_old", [SHEETS])];
    const tree = () => (
      <ConnectionCard
        card={SHEETS_CARD}
        turnId="t1"
        postedAt={POSTED_AT}
        onSelect={onSelect}
      />
    );
    const { rerender } = render(tree());
    expect(screen.queryByText("Connected")).toBeNull();
    expect(screen.getByRole("button", { name: "Connect" })).toBeTruthy();
    expect(screen.getByText("Choose a Google account")).toBeTruthy();

    googleCredentials.current = [
      row("goac_old", [SHEETS]),
      {
        ...row("goac_new", [SHEETS], "active", "2026-01-02T00:05:00"),
        credential_name: "Work",
      },
    ];
    rerender(tree());
    expect(screen.getByText("Connected")).toBeTruthy();
    expect(screen.getAllByText("Work")).toHaveLength(2);
    // Without a sign-in from this card, and with organization accounts, the picker asks.
    expect(onSelect).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: /Work/ }));
    expect(onSelect).toHaveBeenCalledWith("goac_new");
  });

  it("names Outlook, not Google, in an Outlook card's account choices, and connects with send access for sending", async () => {
    const mine = {
      id: "moac_mail",
      organization_id: "o_1",
      credential_name: "Mail",
      email_address: "mail@example.com",
      state: "active",
      scopes_granted: ["Mail.Read"],
    };
    microsoftCredentials.current = [
      mine,
      {
        ...mine,
        id: "moac_teammate",
        credential_name: "Teammate",
        email_address: "teammate@example.com",
        is_shared: true,
        connected_by_you: false,
        shared_by: "user_teammate",
      },
    ];
    const outlookCard: ConnectionCardData = {
      integrationId: "outlook",
      integrationName: "Outlook",
      provider: "microsoft",
      scopeProfile: null,
      requiredScopes: ["Mail.Read"],
      reconnectConnectionId: null,
    };
    const queryClient = new QueryClient();
    const { rerender } = render(
      <QueryClientProvider client={queryClient}>
        <ConnectionCard card={outlookCard} />
      </QueryClientProvider>,
    );

    expect(screen.getByText("Choose an Outlook account")).toBeTruthy();
    expect(screen.getByRole("button", { name: /Teammate/ })).toBeTruthy();
    expect(screen.queryByText(/Google/)).toBeNull();

    // A read-only account cannot serve a sending step: the card adds sending to it in place, or connects a new account
    // with send access.
    const { popup } = stubPopup();
    const sent: Record<string, unknown>[] = [];
    startAuthorize.mockImplementation(async (request) => {
      sent.push(request);
      return {
        authorize_url: "https://login.example/oauth?state=s",
        state: "s",
      };
    });
    const channels = new Set<{
      onmessage: ((event: MessageEvent) => void) | null;
    }>();
    vi.stubGlobal(
      "BroadcastChannel",
      class {
        onmessage: ((event: MessageEvent) => void) | null = null;
        constructor() {
          channels.add(this);
        }
        postMessage(data: unknown) {
          for (const channel of channels) {
            if (channel !== this) channel.onmessage?.({ data } as MessageEvent);
          }
        }
        close() {
          channels.delete(this);
        }
      },
    );
    const picks: string[] = [];
    const sendCard = () => (
      <QueryClientProvider client={queryClient}>
        <ConnectionCard
          card={{
            ...outlookCard,
            scopeProfile: "outlook_mail_send",
            requiredScopes: ["Mail.Read", "Mail.Send"],
          }}
          postedAt={POSTED_AT}
          onSelect={(connectionId) => picks.push(connectionId)}
        />
      </QueryClientProvider>
    );
    rerender(sendCard());
    expect(screen.queryByText("Choose an Outlook account")).toBeNull();
    // Only the person who connected an account can add a permission to it.
    expect(screen.queryByText(/Teammate/)).toBeNull();
    expect(
      screen.getByText(
        (_, node) => node?.textContent === "Read only: Mail (mail@example.com)",
      ),
    ).toBeTruthy();
    fireEvent.click(
      screen.getByRole("button", {
        name: "Enable sending for Mail (mail@example.com)",
      }),
    );
    await waitFor(() =>
      expect(sent).toEqual([
        expect.objectContaining({
          credential_id: "moac_mail",
          scope_profile: "outlook_mail_send",
        }),
      ]),
    );
    const waiting = screen.getByRole("button", {
      name: "Waiting for sign-in…",
    }) as HTMLButtonElement;
    expect(waiting.disabled).toBe(true);
    popup.closed = true;
    fireEvent.click(
      await screen.findByRole("button", { name: "Connect" }, { timeout: 2000 }),
    );
    await waitFor(() => expect(sent).toHaveLength(2));
    expect(sent[1]).toMatchObject({
      credential_id: undefined,
      scope_profile: "outlook_mail_send",
    });
    // An account with no recorded Microsoft identity cannot be widened in place, so the card stops offering it.
    startAuthorize.mockRejectedValue({
      response: {
        status: 409,
        data: {
          detail:
            "This Microsoft connection has no recorded account identity. Create a new connection instead.",
        },
      },
    });
    await screen.findByRole("button", { name: "Connect" }, { timeout: 2000 });
    fireEvent.click(
      screen.getByRole("button", {
        name: "Enable sending for Mail (mail@example.com)",
      }),
    );
    await waitFor(() => expect(screen.queryByText(/Read only/)).toBeNull());
    expect(
      (screen.getByRole("button", { name: "Connect" }) as HTMLButtonElement)
        .disabled,
    ).toBe(false);

    // The new account can reach the card's list, turning it to Connected, before the sign-in has verified it; it is
    // still sent as the pick, once.
    startAuthorize.mockResolvedValue({
      authorize_url: "https://login.example/oauth?state=n",
      state: "n",
    });
    const created = {
      ...mine,
      id: "moac_new",
      credential_name: "New",
      email_address: "new@example.com",
      scopes_granted: ["Mail.Read", "Mail.Send"],
      created_at: "2026-01-02T00:05:00",
    };
    let finishVerification!: () => void;
    microsoftListResponse.current = new Promise((resolve) => {
      finishVerification = () => resolve({ data: { credentials: [created] } });
    });
    popup.closed = false;
    fireEvent.click(screen.getByRole("button", { name: "Connect" }));
    await screen.findByRole("button", { name: "Waiting for sign-in…" });
    broadcastMicrosoftPopupResult("n", "moac_new");
    microsoftCredentials.current = [mine, created];
    rerender(sendCard());
    expect(screen.getByText("Connected")).toBeTruthy();
    expect(picks).toEqual([]);
    await act(async () => finishVerification());
    await waitFor(() => expect(picks).toEqual(["moac_new"]));
  });
  it("reconnects a saved Gmail account with Google sign-in", () => {
    startAuthorize.mockClear();
    const open = vi.spyOn(window, "open").mockReturnValue(null);
    googleCredentials.current = [row("goac_gmail", [GMAIL], "error")];
    render(
      <ConnectionCard
        card={{ ...GMAIL_CARD, reconnectConnectionId: "goac_gmail" }}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Reconnect" }));
    expect(open).toHaveBeenCalledOnce();
    open.mockRestore();
    googleCredentials.current = [];
  });
  it("keeps the start failure visible on a 409", async () => {
    startAuthorize.mockReset();
    startAuthorize.mockRejectedValue({ response: { status: 409 } });
    const popup = {
      location: { assign: vi.fn() },
      close: vi.fn(),
      closed: false,
      opener: null,
    };
    const open = vi
      .spyOn(window, "open")
      .mockReturnValue(popup as unknown as Window);
    render(<ConnectionCard card={GMAIL_CARD} />);

    fireEvent.click(screen.getByRole("button", { name: "Connect" }));

    expect(
      await screen.findByText("Could not start the connection."),
    ).toBeTruthy();
    open.mockRestore();
    startAuthorize.mockReset();
  });
});
