import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { GoogleOAuthCallback } from "./GoogleOAuthCallback";

function capturePopupResults() {
  const results: unknown[] = [];
  vi.stubGlobal(
    "BroadcastChannel",
    class {
      constructor(private name: string) {}
      postMessage(value: unknown) {
        if (this.name === "skyvern:google-oauth-popup-result")
          results.push(value);
      }
      close() {}
    },
  );
  return results;
}

afterEach(() => vi.unstubAllGlobals());

const {
  broadcast,
  clearStored,
  closePopup,
  storedIntegrationId,
  submitCallback,
  toast,
} = vi.hoisted(() => ({
  broadcast: vi.fn(),
  clearStored: vi.fn(),
  closePopup: vi.fn<(popup?: Window, isPopup?: boolean) => boolean>(() => true),
  storedIntegrationId: { current: "google_sheets" as string | null },
  submitCallback: vi.fn(
    async (): Promise<{ credential: object; is_reconnect?: boolean }> => ({
      credential: {},
    }),
  ),
  toast: vi.fn(),
}));

vi.mock("@/hooks/useGoogleOAuthCredentials", async (importOriginal) => ({
  ...(await importOriginal<
    typeof import("@/hooks/useGoogleOAuthCredentials")
  >()),
  broadcastGoogleOAuthCredentialsChanged: broadcast,
  useGoogleOAuthCredentials: () => ({
    submitOAuthCallbackAsync: submitCallback,
  }),
}));
vi.mock("@/components/ui/use-toast", () => ({
  useToast: () => ({ toast }),
}));
vi.mock("./googleOAuth", () => ({
  clearStoredGoogleOAuthIntegrationIdForState: clearStored,
  getStoredGoogleOAuthIntegrationIdForState: () => storedIntegrationId.current,
}));
vi.mock("./googleOAuthPopup", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./googleOAuthPopup")>()),
  closeGoogleOAuthPopupIfMarked: closePopup,
}));

describe("GoogleOAuthCallback", () => {
  beforeEach(() => {
    broadcast.mockReset();
    clearStored.mockReset();
    closePopup.mockReset().mockReturnValue(true);
    storedIntegrationId.current = "google_sheets";
    submitCallback.mockReset().mockResolvedValue({ credential: {} });
    toast.mockReset();
  });

  it("closes and broadcasts after a stable host bounces back to this origin", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter
          initialEntries={[
            "/integrations/google/callback?credential_id=goac_1&success=1&state=state_1",
          ]}
        >
          <Routes>
            <Route
              path="/integrations/google/callback"
              element={<GoogleOAuthCallback />}
            />
            <Route path="/integrations" element={<div>Integrations</div>} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    await waitFor(() => expect(closePopup).toHaveBeenCalledTimes(1));
    expect(submitCallback).not.toHaveBeenCalled();
    expect(clearStored).toHaveBeenCalledWith("state_1");
    expect(broadcast).toHaveBeenCalledTimes(1);

    cleanup();
    storedIntegrationId.current = null;
    const results = capturePopupResults();
    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter
          initialEntries={[
            "/integrations/google/callback?credential_id=goac_1&success=1&state=state_1.skyvern-popup",
          ]}
        >
          <Routes>
            <Route
              path="/integrations/google/callback"
              element={<GoogleOAuthCallback />}
            />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    await waitFor(() =>
      expect(results).toEqual([
        { state: "state_1", credentialId: "goac_1", isNew: false },
      ]),
    );
  });

  it("does not announce an unrecognized bounced OAuth state", async () => {
    storedIntegrationId.current = null;
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { findByText } = render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter
          initialEntries={[
            "/integrations/google/callback?credential_id=goac_1&success=1&state=forged",
          ]}
        >
          <Routes>
            <Route
              path="/integrations/google/callback"
              element={<GoogleOAuthCallback />}
            />
            <Route path="/integrations" element={<div>Integrations</div>} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(await findByText("Integrations")).not.toBeNull();
    expect(closePopup).not.toHaveBeenCalled();
    expect(broadcast).not.toHaveBeenCalled();
    expect(clearStored).not.toHaveBeenCalled();

    cleanup();
    const results = capturePopupResults();
    const toasts: unknown[] = [];
    toast.mockImplementation((value) => {
      toasts.push(value);
    });
    let closed = false;
    closePopup.mockImplementation((_window, popup) => {
      closed = popup === true;
      return closed;
    });
    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter
          initialEntries={[
            "/integrations/google/callback?credential_id=goac_1&success=1&state=forged.skyvern-popup",
          ]}
        >
          <Routes>
            <Route
              path="/integrations/google/callback"
              element={<GoogleOAuthCallback />}
            />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    await waitFor(() =>
      expect(results).toEqual([
        { state: "forged", credentialId: "goac_1", isNew: false },
      ]),
    );
    await act(async () => {
      await Promise.resolve();
    });
    expect(closed).toBe(true);
    expect(toasts).toEqual([]);
  });

  it("closes a reconnect popup after exchanging the authorization code", async () => {
    storedIntegrationId.current = null;
    submitCallback.mockResolvedValue({
      credential: { id: "goac_1" },
      is_reconnect: true,
    });
    const results = capturePopupResults();
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { queryByText } = render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter
          initialEntries={[
            "/integrations/google/callback?code=code_1&state=state_1.skyvern-popup",
          ]}
        >
          <Routes>
            <Route
              path="/integrations/google/callback"
              element={<GoogleOAuthCallback />}
            />
            <Route path="/integrations" element={<div>Integrations</div>} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    await waitFor(() => expect(closePopup).toHaveBeenCalledTimes(1));
    expect(submitCallback).toHaveBeenCalledWith({
      code: "code_1",
      state: "state_1",
    });
    expect(queryByText("Integrations")).toBeNull();
    expect(results).toEqual([
      { state: "state_1", credentialId: "goac_1", isNew: false },
    ]);
  });

  it.each([
    ["provider cancellation", "?error=access_denied&state=state_1", false],
    ["missing parameters", "?state=state_1", false],
    ["an expired or failed exchange", "?code=code_1&state=state_1", true],
  ])(
    "closes the Ember card's popup on %s and stays put otherwise",
    async (_case, query, exchangeFails) => {
      if (exchangeFails) {
        submitCallback.mockRejectedValue(new Error("consent expired"));
      }
      const page = (callbackQuery = query) => (
        <QueryClientProvider
          client={
            new QueryClient({ defaultOptions: { queries: { retry: false } } })
          }
        >
          <MemoryRouter
            initialEntries={[`/integrations/google/callback${callbackQuery}`]}
          >
            <Routes>
              <Route
                path="/integrations/google/callback"
                element={<GoogleOAuthCallback />}
              />
              <Route path="/integrations" element={<div>Integrations</div>} />
            </Routes>
          </MemoryRouter>
        </QueryClientProvider>
      );

      const first = render(page());
      await waitFor(() => expect(closePopup).toHaveBeenCalledTimes(1));
      expect(first.queryByText("Integrations")).toBeNull();
      first.unmount();

      closePopup.mockReset().mockReturnValue(false);
      const second = render(page());
      expect(await second.findByText("Integrations")).toBeTruthy();
      second.unmount();

      if (_case === "provider cancellation") {
        let closed = false;
        closePopup.mockImplementation((_popup, isPopup) => {
          closed = Boolean(isPopup);
          return closed;
        });
        const preview = render(page(`${query}.skyvern-popup`));
        await waitFor(() => expect(closed).toBe(true));
        expect(preview.queryByText("Integrations")).toBeNull();
      }
      if (_case === "an expired or failed exchange") {
        const failed = render(page("?code=code_1&state=state_1.skyvern-popup"));
        expect((await failed.findByRole("alert")).textContent).toContain(
          "consent expired",
        );
        expect(failed.queryByText("Integrations")).toBeNull();
      }
    },
  );
});
