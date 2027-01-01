// @vitest-environment jsdom

import type { ReactNode } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  act,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

const { getMock, postMock, patchMock, deleteMock, toastMock } = vi.hoisted(
  () => ({
    getMock: vi.fn(),
    postMock: vi.fn(),
    patchMock: vi.fn(),
    deleteMock: vi.fn(),
    toastMock: vi.fn(),
  }),
);

vi.mock("@/hooks/useCredentialGetter", () => ({
  useCredentialGetter: () => null,
}));
vi.mock("@/api/AxiosClient", () => ({
  getClient: () =>
    Promise.resolve({
      get: getMock,
      post: postMock,
      patch: patchMock,
      delete: deleteMock,
    }),
}));
vi.mock("@/components/ui/use-toast", () => ({
  useToast: () => ({ toast: toastMock }),
}));

import { useGoogleOAuthCredentials } from "./useGoogleOAuthCredentials";
import { useMicrosoftOAuthCredentials } from "./useMicrosoftOAuthCredentials";
import {
  broadcastMicrosoftPopupResult,
  useMicrosoftConnectInPlace,
} from "./useMicrosoftConnectInPlace";
import { GoogleOAuthCredentialSelector } from "@/routes/workflows/components/GoogleOAuthCredentialSelector";
import { MicrosoftOAuthCredentialSelector } from "@/routes/workflows/components/MicrosoftOAuthCredentialSelector";
import { PageSlotsProvider, type PermissionsState } from "@/store/PageSlots";
import { useConnectedAccountStore } from "@/components/google-account/connectedAccountStore";

const memberPermissions: PermissionsState = {
  status: "ready",
  data: {
    organization_id: "org_1",
    user_id: "user_1",
    auth_kind: "bearer",
    org_role: "org:member",
    role: "member",
    capabilities: [],
  },
};

const withCapability = (capability: string): PermissionsState => ({
  status: "ready",
  data: {
    ...memberPermissions.data!,
    capabilities: [{ capability, allowed: true, reason: "role" }],
  },
});

function makeWrapper(
  permissions: PermissionsState = memberPermissions,
  queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  }),
) {
  return function Wrapper({ children }: { children: ReactNode }) {
    return (
      <QueryClientProvider client={queryClient}>
        <PageSlotsProvider value={{ permissions }}>
          {children}
        </PageSlotsProvider>
      </QueryClientProvider>
    );
  };
}

afterEach(() => {
  cleanup();
  getMock.mockReset();
  postMock.mockReset();
  patchMock.mockReset();
  deleteMock.mockReset();
  useConnectedAccountStore.setState({ openId: null, leaving: 0 });
});

it.each([
  ["Google", useGoogleOAuthCredentials, "/google/oauth/credentials"],
  ["Microsoft", useMicrosoftOAuthCredentials, "/microsoft/oauth/credentials"],
])(
  "loads Member-safe %s credentials even when no list capability is returned",
  async (_provider, useHook, listPath) => {
    getMock.mockResolvedValue({
      data: {
        credentials: [{ id: "member-visible-credential" }],
        action_fit: {
          "member-visible-credential": { "outlook.read_inbox": "yes" },
        },
      },
    });

    const { result, unmount } = renderHook(() => useHook(), {
      wrapper: makeWrapper(),
    });

    await waitFor(() => expect(getMock).toHaveBeenCalledWith(listPath));
    await waitFor(() =>
      expect(result.current.credentials).toMatchObject([
        {
          id: "member-visible-credential",
          action_fit: { "outlook.read_inbox": "yes" },
        },
      ]),
    );

    unmount();
    if (_provider === "Google") {
      getMock.mockResolvedValue({
        data: {
          credentials: [{ id: "own", is_shared: false, can_share: true }],
          gmail_organize_available: true,
          connected_by_you: { own: true },
        },
      });
      const { result: google } = renderHook(() => useGoogleOAuthCredentials(), {
        wrapper: makeWrapper(),
      });
      await waitFor(() =>
        expect(google.current.credentials).toMatchObject([
          { is_shared: false },
        ]),
      );
      getMock.mockRejectedValue(new Error("The list did not load"));
      postMock.mockResolvedValue({ data: { success: true } });
      await act(() =>
        google.current.setSharingAsync({ credentialId: "own", shared: true }),
      );
      await waitFor(() => expect(google.current.error).toBeTruthy());
      expect(google.current.gmailOrganizeAvailable).toBe(true);
      expect(google.current.credentials).toMatchObject([
        {
          is_shared: true,
          can_share: false,
          can_make_personal: false,
          connected_by_you: true,
        },
      ]);
      const shows = (is_shared: boolean) =>
        waitFor(() =>
          expect(google.current.credentials).toMatchObject([{ is_shared }]),
        );
      const otherTab = new BroadcastChannel("skyvern:google-oauth-credentials");
      const loadPersonal = async () => {
        getMock.mockResolvedValueOnce({
          data: { credentials: [{ id: "own", is_shared: false }] },
        });
        otherTab.postMessage("invalidate");
        await shows(false);
      };
      await loadPersonal();
      postMock.mockRejectedValueOnce(new Error("The answer was lost"));
      await act(() =>
        google.current
          .setSharingAsync({ credentialId: "own", shared: true })
          .catch(() => undefined),
      );
      await shows(true);
      // Another tab shares the account before the answer to an older choice is here.
      await loadPersonal();
      let answer!: (value: object) => void;
      postMock.mockReturnValueOnce(
        new Promise((resolve) => {
          answer = resolve;
        }),
      );
      const personal = google.current.setSharingAsync({
        credentialId: "own",
        shared: false,
      });
      otherTab.postMessage({ sharedId: "own" });
      await shows(true);
      answer({});
      await act(() => personal);
      await waitFor(() => expect(google.current.savingSharingIds).toEqual([]));
      await shows(true);
      // A load that a sign-in waits for ends with the new list.
      getMock.mockReturnValueOnce(new Promise(() => {}));
      getMock.mockResolvedValue({
        data: { credentials: [{ id: "own" }, { id: "new" }] },
      });
      const reload = google.current.refetchCredentials();
      otherTab.postMessage({ sharedId: "own" });
      await act(async () =>
        expect((await reload).data).toMatchObject({
          credentials: [{ id: "own" }, { id: "new" }],
        }),
      );
      otherTab.close();
      return;
    }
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
    const popup = {
      sessionStorage: window.sessionStorage,
      location: { assign: () => {} },
      close: () => {},
      opener: null,
    };
    const open = vi
      .spyOn(window, "open")
      .mockReturnValue(popup as unknown as Window);
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const oldCredential = {
      id: "old",
      state: "active",
      scopes_granted: ["Mail.Read"],
    };
    const newCredential = {
      id: "new",
      state: "active",
      scopes_granted: ["Mail.Read"],
    };
    const otherCredential = {
      id: "other",
      state: "active",
      scopes_granted: ["Mail.Read"],
    };
    const requestedUrls: string[] = [];
    let newAccountConnected = false;
    getMock.mockImplementation(async (url: string) => {
      requestedUrls.push(url);
      return {
        data: {
          credentials: [
            oldCredential,
            otherCredential,
            ...(newAccountConnected ? [newCredential] : []),
          ],
          ...(newAccountConnected && {
            action_fit: { new: { "outlook.read_inbox": "yes" } },
          }),
        },
      };
    });
    postMock.mockResolvedValue({
      data: {
        state: "popup-state",
        authorize_url: "https://example.test/authorize?state=popup-state",
      },
    });
    let selected = "";
    let cacheWhenSelected: unknown;
    const connected = renderHook(
      () => {
        const accounts = useMicrosoftOAuthCredentials({ includeEmail: true });
        const organizeAccounts = useMicrosoftOAuthCredentials({
          includeEmail: true,
          outlookOrganizeOnly: true,
        });
        const signIn = useMicrosoftConnectInPlace((id) => {
          selected = id;
          cacheWhenSelected = queryClient.getQueryData([
            "microsoftOAuthCredentials",
            "includeEmail",
          ]);
        });
        return { accounts, organizeAccounts, signIn };
      },
      {
        wrapper: makeWrapper(
          withCapability("microsoft_oauth.authorize"),
          queryClient,
        ),
      },
    );
    await waitFor(() =>
      expect(connected.result.current.accounts.credentials).toEqual([
        oldCredential,
        otherCredential,
      ]),
    );
    await waitFor(() =>
      expect(connected.result.current.organizeAccounts.credentials).toEqual([
        oldCredential,
        otherCredential,
      ]),
    );
    expect(requestedUrls).toContain(
      "/microsoft/oauth/credentials?include_email=true&outlook_organize_only=true",
    );
    await act(async () => connected.result.current.signIn.connect());
    let finishOldRequest!: (value: {
      data: { credentials: (typeof oldCredential)[] };
    }) => void;
    let markOldRequestStarted!: () => void;
    const oldRequestStarted = new Promise<void>((resolve) => {
      markOldRequestStarted = resolve;
    });
    const oldResponse = new Promise<{
      data: { credentials: (typeof oldCredential)[] };
    }>((resolve) => {
      finishOldRequest = resolve;
    });
    getMock.mockImplementationOnce(() => {
      markOldRequestStarted();
      return oldResponse;
    });
    let oldRefetch!: Promise<void>;
    await act(async () => {
      oldRefetch = queryClient.refetchQueries({
        queryKey: ["microsoftOAuthCredentials", "includeEmail"],
        exact: true,
      });
      await oldRequestStarted;
    });
    newAccountConnected = true;
    await act(async () => broadcastMicrosoftPopupResult("wrong-state", "new"));
    expect(selected).toBe("");
    await act(async () => broadcastMicrosoftPopupResult("popup-state", "new"));
    await waitFor(() => expect(selected).toBe("new"));
    expect(cacheWhenSelected).toEqual([
      { ...oldCredential, action_fit: undefined },
      { ...otherCredential, action_fit: undefined },
      { ...newCredential, action_fit: { "outlook.read_inbox": "yes" } },
    ]);
    await waitFor(() =>
      expect(connected.result.current.organizeAccounts.credentials).toEqual([
        { ...oldCredential, action_fit: undefined },
        { ...otherCredential, action_fit: undefined },
        { ...newCredential, action_fit: { "outlook.read_inbox": "yes" } },
      ]),
    );
    expect(
      requestedUrls.filter((url) => url.includes("outlook_organize_only=true"))
        .length,
    ).toBeGreaterThanOrEqual(2);
    await act(async () => {
      finishOldRequest({ data: { credentials: [oldCredential] } });
      await oldRefetch;
    });
    expect(selected).toBe("new");
    expect(
      queryClient.getQueryData(["microsoftOAuthCredentials", "includeEmail"]),
    ).toEqual(cacheWhenSelected);
    connected.unmount();
    open.mockRestore();
    vi.unstubAllGlobals();
  },
);

it.each([
  [
    "Google",
    GoogleOAuthCredentialSelector,
    "/google/oauth/credentials?include_email=true",
  ],
  [
    "Microsoft",
    MicrosoftOAuthCredentialSelector,
    "/microsoft/oauth/credentials",
  ],
])(
  "keeps the %s connect option disabled for Members",
  async (_provider, Selector, listPath) => {
    getMock.mockResolvedValue({ data: { credentials: [] } });

    render(
      <Selector
        nodeId="node_1"
        value=""
        onChange={vi.fn()}
        requiredScopes={[]}
      />,
      { wrapper: makeWrapper() },
    );

    await waitFor(() => expect(getMock).toHaveBeenCalledWith(listPath));
    fireEvent.click(screen.getByRole("combobox"));
    expect(
      screen
        .getByRole("option", {
          name:
            _provider === "Google"
              ? "Connect a Google account (admin required)"
              : "Connect new account (admin required)",
        })
        .getAttribute("aria-disabled"),
    ).toBe("true");
  },
);

it.each([
  ["Google", useGoogleOAuthCredentials, "/google/oauth/credentials"],
  ["Microsoft", useMicrosoftOAuthCredentials, "/microsoft/oauth/credentials"],
])(
  "loads Member-safe %s credentials while permissions are unresolved",
  async (_provider, useHook, listPath) => {
    getMock.mockResolvedValue({ data: { credentials: [] } });

    renderHook(() => useHook(), {
      wrapper: makeWrapper({ status: "loading" }),
    });

    await waitFor(() => expect(getMock).toHaveBeenCalledWith(listPath));
  },
);

it.each([
  ["Google", useGoogleOAuthCredentials, "/google/oauth/credentials"],
  ["Microsoft", useMicrosoftOAuthCredentials, "/microsoft/oauth/credentials"],
])(
  "blocks %s OAuth mutations for Members but retains credential listing",
  async (_provider, useHook, listPath) => {
    getMock.mockResolvedValue({
      data: { credentials: [], gmail_organize_available: false },
    });

    const { result, unmount } = renderHook(() => useHook(), {
      wrapper: makeWrapper(),
    });

    await waitFor(() => expect(getMock).toHaveBeenCalledWith(listPath));
    // The card of a new account that waits behind a dialog survives the start of another sign-in.
    useConnectedAccountStore.getState().open("goac_waits");
    await expect(result.current.startAuthorize({} as never)).rejects.toThrow(
      "Organization admin access is required",
    );
    expect(useConnectedAccountStore.getState()).toMatchObject({
      openId: "goac_waits",
      leaving: 0,
    });
    await expect(
      result.current.submitOAuthCallbackAsync({ code: "code", state: "state" }),
    ).rejects.toThrow("Organization admin access is required");
    await expect(
      result.current.renameCredentialAsync({
        credentialId: "credential",
        credentialName: "name",
      }),
    ).rejects.toThrow("Organization admin access is required");
    await expect(
      result.current.deleteCredentialAsync("credential"),
    ).rejects.toThrow("Organization admin access is required");

    expect(postMock).not.toHaveBeenCalled();
    expect(patchMock).not.toHaveBeenCalled();
    expect(deleteMock).not.toHaveBeenCalled();
    if (_provider === "Microsoft") return;

    await waitFor(() =>
      expect(result.current).toMatchObject({
        credentials: [],
        gmailOrganizeAvailable: false,
      }),
    );
    unmount();
    const otherTab = new BroadcastChannel("skyvern:google-oauth-credentials");
    const list = (is_shared: boolean, credential_name = "Reports") => ({
      data: { credentials: [{ id: "own", is_shared, credential_name }] },
    });
    deleteMock.mockResolvedValue({});
    for (const change of [{ sharedId: "own" }, "invalidate", "disconnect"]) {
      const queryClient = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      const wrapper = makeWrapper(
        withCapability("google_oauth.delete"),
        queryClient,
      );
      const { result: here } = renderHook(
        () => useGoogleOAuthCredentials({ enabled: false }),
        { wrapper },
      );
      const makeChange = () =>
        change === "disconnect"
          ? here.current.deleteCredential("another")
          : otherTab.postMessage(change);
      let finishOld!: () => void;
      const holdOldAnswer = () =>
        getMock.mockReturnValueOnce(
          new Promise((resolve) => {
            finishOld = () => resolve(list(false));
          }),
        );
      holdOldAnswer();
      getMock.mockImplementationOnce(async () => {
        finishOld();
        return list(true);
      });
      const shown = new Set<boolean | undefined>();
      const first = renderHook(
        () => {
          const google = useGoogleOAuthCredentials();
          if (!google.isLoading) shown.add(google.credentials[0]?.is_shared);
          return google;
        },
        { wrapper },
      );
      expect(first.result.current.isLoading).toBe(true);
      expect(first.result.current.gmailOrganizeAvailable).toBeUndefined();
      makeChange();
      await waitFor(() =>
        expect(first.result.current.credentials[0]?.is_shared).toBe(true),
      );
      expect(shown).toEqual(new Set([true]));
      // A list that leaves the screen while it loads learns of the change as well.
      holdOldAnswer();
      void first.result.current.refetchCredentials();
      first.unmount();
      makeChange();
      await waitFor(() => expect(queryClient.isFetching()).toBe(0));
      finishOld();
      getMock.mockResolvedValueOnce(list(true, "Reports 2027"));
      const back = renderHook(() => useGoogleOAuthCredentials(), { wrapper });
      await waitFor(() => expect(back.result.current.isFetching).toBe(false));
      expect(back.result.current.credentials[0]).toMatchObject({
        is_shared: true,
        credential_name: "Reports 2027",
      });
      back.unmount();
    }
    otherTab.close();

    postMock.mockResolvedValue({ data: {} });
    for (const signInWindow of [true, false]) {
      const { result: admin } = renderHook(
        () => useGoogleOAuthCredentials({ enabled: false, signInWindow }),
        { wrapper: makeWrapper(withCapability("google_oauth.authorize")) },
      );
      await act(() => admin.current.startAuthorize({} as never));
      // A sign-in without its own window takes this page, so the card waits.
      expect(useConnectedAccountStore.getState()).toMatchObject({
        openId: "goac_waits",
        leaving: signInWindow ? 0 : 1,
      });
    }
  },
);
