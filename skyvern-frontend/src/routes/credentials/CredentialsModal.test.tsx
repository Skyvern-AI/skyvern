// @vitest-environment jsdom

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  cleanup,
} from "@testing-library/react";
import { AxiosError, AxiosHeaders } from "axios";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { getClient } from "@/api/AxiosClient";
import {
  type CreateCredentialRequest,
  type CredentialApiResponse,
  PINNED_RESIDENTIAL_ISP_PROXY_LOCATION,
} from "@/api/types";
import CloudContext from "@/store/CloudContext";
import { PageSlotsProvider, type PermissionsState } from "@/store/PageSlots";

import {
  CredentialAuthenticatorSupportProvider,
  type CredentialAdditionalTwoFactorMethod,
} from "./CredentialAuthenticatorSupportContext";
import { getAuthenticatorKeyError } from "./credentialTotpValidation";
import { CredentialsModal } from "./CredentialsModal";
import {
  chooseMethod,
  openMenu,
  sampleAuthenticatorApp,
} from "@/testUtils/credentialWindow";
import { CredentialModalTypes } from "./useCredentialModalState";

const postMock = vi.hoisted(() => vi.fn());
const patchMock = vi.hoisted(() => vi.fn());
const deleteMock = vi.hoisted(() => vi.fn());
const getMock = vi.hoisted(() => vi.fn());
const toastMock = vi.hoisted(() => vi.fn());
const mockEmailCredentials = vi.hoisted(() => ({
  google: vi.fn(),
  microsoft: vi.fn(),
}));

function permissionsForCredentialDelete(allowed: boolean): PermissionsState {
  return {
    status: "ready",
    data: {
      organization_id: "org_1",
      user_id: allowed ? "user_admin" : "user_member",
      auth_kind: "bearer",
      org_role: allowed ? "org:admin" : "org:member",
      role: allowed ? "admin" : "member",
      capabilities: [
        { capability: "credential.delete", allowed, reason: "role" },
        { capability: "email_forwarding.list", allowed, reason: "role" },
        { capability: "email_forwarding.create", allowed, reason: "role" },
      ],
    },
  };
}

const adminPermissions = permissionsForCredentialDelete(true);
const memberPermissions = permissionsForCredentialDelete(false);

vi.mock("@/api/AxiosClient", () => ({
  getClient: vi.fn(async () => ({
    post: postMock,
    patch: patchMock,
    delete: deleteMock,
    get: getMock,
  })),
}));

vi.mock("@/components/ui/use-toast", () => ({
  toast: toastMock,
}));

vi.mock("@/hooks/useCredentialGetter", () => ({
  useCredentialGetter: () => null,
}));

vi.mock("@/hooks/useCustomCredentialServiceConfig", () => ({
  useCustomCredentialServiceConfig: () => ({ parsedConfig: null }),
}));

vi.mock("@/hooks/useGoogleOAuthCredentials", async (importActual) => {
  const actual =
    await importActual<typeof import("@/hooks/useGoogleOAuthCredentials")>();
  return {
    ...actual,
    useGoogleOAuthCredentials: mockEmailCredentials.google,
  };
});

vi.mock("@/hooks/useMicrosoftOAuthCredentials", async (importActual) => {
  const actual =
    await importActual<typeof import("@/hooks/useMicrosoftOAuthCredentials")>();
  return {
    ...actual,
    useMicrosoftOAuthCredentials: mockEmailCredentials.microsoft,
  };
});

const credentialList = vi.hoisted(() => ({
  data: [] as { name: string }[] | undefined,
}));
vi.mock("@/routes/workflows/hooks/useCredentialsQuery", () => ({
  useCredentialsQuery: () => credentialList,
}));

// Default off so the existing legacy-path tests are unaffected; the browser-memory
// describe flips it on per-test.
const useFeatureFlagMock = vi.hoisted(() =>
  vi.fn<() => boolean | undefined>(() => false),
);
vi.mock("@/hooks/useFeatureFlag", () => ({
  useFeatureFlag: useFeatureFlagMock,
}));

function installEmailCredentialHooks() {
  mockEmailCredentials.google.mockReturnValue({
    credentials: [
      {
        id: "google-mail",
        organization_id: "org_1",
        credential_name: "Default",
        state: "active",
        scopes_granted: ["https://www.googleapis.com/auth/gmail.readonly"],
        email_address: "connected@gmail.test",
        created_at: "2026-07-30T00:00:00Z",
        modified_at: "2026-07-30T00:00:00Z",
      },
    ],
    isLoading: false,
    isFetching: false,
  });
  mockEmailCredentials.microsoft.mockReturnValue({
    credentials: [],
    isLoading: false,
    isFetching: false,
  });
}

function axiosErrorWithDetail(detail: unknown, status = 400): AxiosError {
  const error = new AxiosError("Request failed");
  error.response = {
    data: { detail },
    status,
    statusText: "Bad Request",
    headers: {},
    config: { headers: new AxiosHeaders() },
  };
  return error;
}

function renderPasswordCredentialsModal(
  additionalTwoFactorMethods?: CredentialAdditionalTwoFactorMethod[],
  onOpenChange = vi.fn(),
  onCredentialCreated?: (id: string, name?: string) => void,
  permissions: PermissionsState = adminPermissions,
) {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <PageSlotsProvider value={{ permissions }}>
        <CredentialAuthenticatorSupportProvider
          value={{
            additionalTwoFactorMethods,
            authenticatorApps: [sampleAuthenticatorApp],
          }}
        >
          <MemoryRouter>
            <CredentialsModal
              isOpen
              onOpenChange={onOpenChange}
              onCredentialCreated={onCredentialCreated}
              overrideType={CredentialModalTypes.PASSWORD}
            />
          </MemoryRouter>
        </CredentialAuthenticatorSupportProvider>
      </PageSlotsProvider>
    </QueryClientProvider>,
  );
}

const editingPasswordCredential: CredentialApiResponse = {
  credential_id: "real-cred-id",
  credential_type: "password",
  name: "Acme Login",
  credential: {
    username: "user@example.com",
    totp_type: "none",
    totp_identifier: null,
  },
  browser_profile_id: "existing-profile-id",
  auto_profile_disabled: false,
  tested_url: "https://example.com/login",
  user_context: null,
  save_browser_session_intent: true,
  folder_id: null,
  proxy_location: null,
  proxy_session_id: null,
};

function renderEditPasswordCredentialsModal(
  credential = editingPasswordCredential,
  additionalTwoFactorMethods?: CredentialAdditionalTwoFactorMethod[],
  onCredentialCreated?: (id: string, name?: string) => void,
  defaultTotpType?: "authenticator",
  permissions: PermissionsState = adminPermissions,
  isCloud = false,
) {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <CloudContext.Provider value={isCloud}>
        <PageSlotsProvider value={{ permissions }}>
          <CredentialAuthenticatorSupportProvider
            value={{ additionalTwoFactorMethods }}
          >
            <MemoryRouter>
              <CredentialsModal
                isOpen
                onOpenChange={vi.fn()}
                overrideType={CredentialModalTypes.PASSWORD}
                editingCredential={credential}
                defaultTotpType={defaultTotpType}
                onStartBackgroundTest={vi.fn()}
                onCredentialCreated={onCredentialCreated}
              />
            </MemoryRouter>
          </CredentialAuthenticatorSupportProvider>
        </PageSlotsProvider>
      </CloudContext.Provider>
    </QueryClientProvider>,
  );
}

afterEach(() => {
  cleanup();
  credentialList.data = [];
  vi.clearAllMocks();
  vi.restoreAllMocks();
  getMock.mockReset();
});

describe("getAuthenticatorKeyError", () => {
  it("requires an authenticator key when authenticator 2FA is selected", () => {
    expect(
      getAuthenticatorKeyError({ totp: " ", totp_type: "authenticator" }),
    ).toBe("Paste the setup key to save.");
  });

  it("lets backend validation decide authenticator key format", () => {
    expect(
      getAuthenticatorKeyError({
        totp: "provider-specific-payload",
        totp_type: "authenticator",
      }),
    ).toBeNull();
  });

  it("does not validate the key for email, text, extension, or disabled 2FA methods", () => {
    expect(
      getAuthenticatorKeyError({ totp: "", totp_type: "email" }),
    ).toBeNull();
    expect(
      getAuthenticatorKeyError({ totp: "", totp_type: "text" }),
    ).toBeNull();
    expect(
      getAuthenticatorKeyError({ totp: "", totp_type: "none" }),
    ).toBeNull();
    expect(
      getAuthenticatorKeyError({ totp: "", totp_type: "security_device" }),
    ).toBeNull();
  });
});

describe("CredentialsModal additional two-factor methods", () => {
  beforeEach(() => {
    installEmailCredentialHooks();
  });

  it("validates extension state and runs its post-save callback with the created id", async () => {
    const onSaved = vi.fn().mockResolvedValue(undefined);
    const additionalMethod: CredentialAdditionalTwoFactorMethod = {
      value: "security_device",
      requestType: "none",
      label: "Security Device",
      initialState: { deviceCode: "" },
      renderFields: ({ state, setState }) => (
        <label>
          Device code
          <input
            aria-label="Device code"
            value={String(state.deviceCode ?? "")}
            onChange={(event) =>
              setState({ ...state, deviceCode: event.target.value })
            }
          />
        </label>
      ),
      validate: (state) =>
        String(state.deviceCode ?? "").trim()
          ? null
          : "Device code is required.",
      onSaved,
    };
    postMock.mockResolvedValueOnce({
      data: { credential_id: "cred-security-device", name: "credentials" },
    });
    renderPasswordCredentialsModal([additionalMethod]);

    await waitFor(() => {
      expect(screen.getByLabelText("Name for this login")).toBeTruthy();
    });
    const usernameInput = screen.getByLabelText("Username or email");
    expect(usernameInput).toBeTruthy();
    fireEvent.change(usernameInput as HTMLInputElement, {
      target: { value: "user@example.com" },
    });
    const passwordInput = document.querySelector('input[type="password"]');
    expect(passwordInput).toBeTruthy();
    fireEvent.change(passwordInput as HTMLInputElement, {
      target: { value: "password" },
    });

    chooseMethod("Security Device");

    const saveButton = screen.getByRole("button", { name: "Add login" });
    expect((saveButton as HTMLButtonElement).disabled).toBe(false);
    expect(screen.queryByText("Device code is required.")).toBeNull();
    fireEvent.click(saveButton);
    expect(screen.getByText("Device code is required.")).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Device code"), {
      target: { value: "device-value" },
    });
    expect((saveButton as HTMLButtonElement).disabled).toBe(false);
    fireEvent.click(saveButton);

    await waitFor(() => {
      expect(postMock).toHaveBeenCalledWith(
        "/credentials",
        expect.objectContaining({
          credential: {
            username: "user@example.com",
            password: "password",
            totp: null,
            totp_type: "none",
            totp_identifier: null,
          },
        }),
      );
    });
    await waitFor(() => {
      expect(onSaved).toHaveBeenCalledWith(
        expect.objectContaining({
          credentialId: "cred-security-device",
          state: { deviceCode: "device-value" },
          wasSelected: true,
          previouslyConfigured: false,
        }),
      );
    });
    const request = postMock.mock.calls[0]?.[1] as {
      credential: Record<string, unknown>;
    };
    expect(request.credential).not.toHaveProperty("security_device");
  });

  it("surfaces a post-save extension failure as a partial save", async () => {
    const onOpenChange = vi.fn();
    const additionalMethod: CredentialAdditionalTwoFactorMethod = {
      value: "security_device",
      requestType: "none",
      label: "Security Device",
      renderFields: () => null,
      validate: () => null,
      onSaved: vi
        .fn()
        .mockRejectedValue(axiosErrorWithDetail("Device setup failed.")),
    };
    postMock.mockResolvedValueOnce({
      data: { credential_id: "cred-security-device", name: "credentials" },
    });
    renderPasswordCredentialsModal([additionalMethod], onOpenChange);

    await waitFor(() => {
      expect(screen.getByLabelText("Name for this login")).toBeTruthy();
    });
    const usernameInput = screen.getByLabelText("Username or email");
    fireEvent.change(usernameInput as HTMLInputElement, {
      target: { value: "user@example.com" },
    });
    fireEvent.change(document.querySelector('input[type="password"]')!, {
      target: { value: "password" },
    });
    chooseMethod("Security Device");
    fireEvent.click(screen.getByRole("button", { name: "Add login" }));

    await waitFor(() => {
      expect(toastMock).toHaveBeenCalledWith({
        title: "Partial save",
        description: "Device setup failed.",
        variant: "destructive",
      });
    });
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it.each([
    { caller: "an Admin", permissions: adminPermissions, retry: false },
    {
      caller: "capabilities are loading",
      permissions: { status: "loading" },
      retry: true,
    },
    {
      caller: "capabilities errored",
      permissions: { status: "error" },
      retry: true,
    },
  ] as const)(
    "starts with general cleanup for $caller and retries only if forbidden",
    async ({ permissions, retry }) => {
      const onSaved = vi
        .fn()
        .mockRejectedValue(axiosErrorWithDetail("Passkey setup failed."));
      const onCredentialCreated = vi.fn();
      const additionalMethod: CredentialAdditionalTwoFactorMethod = {
        value: "passkey",
        requestType: "passkey",
        label: "Passkey",
        renderFields: () => null,
        validate: () => null,
        onSaved,
      };
      postMock.mockResolvedValueOnce({
        data: { credential_id: "cred-passkey", name: "credentials" },
      });
      if (retry) {
        deleteMock
          .mockRejectedValueOnce(axiosErrorWithDetail("Forbidden", 403))
          .mockResolvedValueOnce({ data: {} });
      } else {
        deleteMock.mockResolvedValueOnce({ data: {} });
      }
      renderPasswordCredentialsModal(
        [additionalMethod],
        vi.fn(),
        onCredentialCreated,
        permissions,
      );

      await waitFor(() => {
        expect(screen.getByLabelText("Name for this login")).toBeTruthy();
      });
      const usernameInput = screen.getByLabelText("Username or email");
      fireEvent.change(usernameInput as HTMLInputElement, {
        target: { value: "user@example.com" },
      });
      fireEvent.change(document.querySelector('input[type="password"]')!, {
        target: { value: "password" },
      });
      chooseMethod("Passkey");
      fireEvent.click(screen.getByRole("button", { name: "Add login" }));

      await waitFor(() => {
        expect(onSaved).toHaveBeenCalledWith(
          expect.objectContaining({ credentialId: "cred-passkey" }),
        );
      });
      expect(postMock.mock.calls[0]?.[0]).toBe("/credentials/passkey/setup");
      expect(getClient).toHaveBeenNthCalledWith(1, null, "sans-api-v1");
      await waitFor(() => {
        expect(deleteMock.mock.calls.map(([path]) => path)).toEqual(
          retry
            ? [
                "/credentials/cred-passkey",
                "/credentials/cred-passkey/temporary",
              ]
            : ["/credentials/cred-passkey"],
        );
      });
      expect(onCredentialCreated).not.toHaveBeenCalled();
    },
  );

  it("runs the configured method callback after turning two-factor off", async () => {
    const onSaved = vi.fn().mockResolvedValue(undefined);
    const additionalMethod: CredentialAdditionalTwoFactorMethod = {
      value: "security_device",
      requestType: "none",
      label: "Security Device",
      initialState: { deviceCode: "" },
      renderFields: () => null,
      validate: () => null,
      onSaved,
    };
    postMock.mockResolvedValueOnce({
      data: { credential_id: "real-cred-id", name: "Acme Login" },
    });
    renderEditPasswordCredentialsModal(
      {
        ...editingPasswordCredential,
        credential: {
          username: "user@example.com",
          totp_type: "security_device",
          totp_identifier: null,
        },
      } as unknown as CredentialApiResponse,
      [additionalMethod],
    );

    fireEvent.change(screen.getByLabelText("Password"), {
      target: { value: "password" },
    });
    chooseMethod("Off");
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));

    // Removing a saved 2FA method now requires confirming an in-app dialog.
    fireEvent.click(await screen.findByRole("button", { name: "Remove" }));

    await waitFor(() => {
      expect(postMock).toHaveBeenCalledWith(
        "/credentials/real-cred-id/update",
        expect.objectContaining({
          credential: expect.objectContaining({ totp_type: "none" }),
        }),
      );
    });
    await waitFor(() => {
      expect(onSaved).toHaveBeenCalledWith(
        expect.objectContaining({
          credentialId: "real-cred-id",
          wasSelected: false,
          previouslyConfigured: true,
        }),
      );
    });
  });

  it.each(["Authenticator app", "Email", "Text message"])(
    "keeps the inline test affordance for %s",
    (methodLabel) => {
      renderPasswordCredentialsModal();

      chooseMethod(methodLabel);

      const inlineTestToggle = screen.getByLabelText(
        "Stay signed in between runs",
      ) as HTMLButtonElement;
      expect(inlineTestToggle.disabled).toBe(false);
      fireEvent.click(inlineTestToggle);
      expect(screen.getByRole("button", { name: "Test" })).toBeTruthy();
      expect(
        screen.queryByText(
          "Inline login testing is not available for this two-factor method.",
        ),
      ).toBeNull();
    },
  );
});

describe("CredentialsModal authenticator save errors", () => {
  async function fillAuthenticatorCredential(totp: string) {
    renderPasswordCredentialsModal();

    await waitFor(() => {
      expect(screen.getByLabelText("Name for this login")).toBeTruthy();
    });
    const usernameInput = screen.getByLabelText("Username or email");
    expect(usernameInput).toBeTruthy();
    fireEvent.change(usernameInput as HTMLInputElement, {
      target: { value: "user@example.com" },
    });
    const passwordInput = document.querySelector('input[type="password"]');
    expect(passwordInput).toBeTruthy();
    fireEvent.change(passwordInput as HTMLInputElement, {
      target: { value: "password" },
    });

    chooseMethod("Authenticator app");
    const authenticatorInput = screen.getByPlaceholderText(
      "Paste the key or a QR code",
    );
    expect(passwordInput?.getAttribute("autocomplete")).toBe("new-password");
    expect(authenticatorInput.getAttribute("autocomplete")).toBe(
      "new-password",
    );
    fireEvent.paste(authenticatorInput, {
      clipboardData: { getData: () => totp },
    });
    if (!(authenticatorInput as HTMLInputElement).readOnly) {
      fireEvent.change(authenticatorInput, { target: { value: totp } });
    }

    return authenticatorInput as HTMLInputElement;
  }

  it("summarizes a rejected QR and submits a pasted replacement URI without displaying it", async () => {
    postMock.mockRejectedValueOnce(
      axiosErrorWithDetail({
        error_code: "authenticator_no_code_secret",
        message: "This QR code enrolls push approval.",
        vendor: "sample",
      }),
    );

    const decodedQrPayload = "sampleauth://activate?code=123456";
    const authenticatorInput =
      await fillAuthenticatorCredential(decodedQrPayload);
    expect(screen.getByAltText("Sample")).toBeTruthy();
    expect(authenticatorInput.value).toBe("No key in this QR code");
    expect(authenticatorInput.readOnly).toBe(true);
    expect(authenticatorInput.getAttribute("aria-invalid")).toBe("false");
    expect(screen.getByText(/On the Sample setup page, pick/)).toBeTruthy();
    const save = screen.getByRole("button", { name: "Add login" });
    fireEvent.click(save);

    await waitFor(() => {
      expect(postMock).toHaveBeenCalledWith(
        "/credentials",
        expect.objectContaining({
          credential: expect.objectContaining({
            totp: decodedQrPayload,
            totp_type: "authenticator",
          }),
        }),
      );
    });
    const submittedCredential = postMock.mock.calls[0]?.[1] as {
      credential: Record<string, unknown>;
    };
    expect(submittedCredential.credential).not.toHaveProperty(
      "additionalTwoFactorState",
    );
    const error = await screen.findByRole("alert");
    expect(error.textContent).toContain("On the Sample setup page, pick");
    expect(screen.getAllByText(/Use a code/)).toHaveLength(1);
    expect(authenticatorInput.value).toBe("No key in this QR code");

    const unknown = "otpauth-migration://offline?data=abc";
    fireEvent.paste(authenticatorInput, {
      clipboardData: { getData: () => unknown },
    });
    expect(authenticatorInput.value).toBe("Can't read this QR code");
    expect(
      screen.getByText(
        /Get the setup key from the website’s security settings/,
      ),
    ).toBeTruthy();
    postMock.mockRejectedValueOnce(
      axiosErrorWithDetail({
        error_code: "authenticator_totp_config_unsupported",
        message: "Unsupported setup key.",
      }),
    );
    fireEvent.click(save);
    expect((await screen.findByRole("alert")).textContent).toContain(
      "Unsupported setup key.",
    );
    expect(postMock.mock.calls[1]?.[1].credential.totp).toBe(unknown);
    expect(
      screen.queryByText(
        /Get the setup key from the website’s security settings/,
      ),
    ).toBeNull();

    const uri =
      "otpauth://totp/Other:ops@example.com?secret=JBSWY3DPEHPK3PXP&issuer=Vendor%20portal";
    fireEvent.paste(authenticatorInput, {
      clipboardData: { getData: () => uri },
    });
    expect(authenticatorInput.value).toBe("Key read from QR code");
    expect(screen.queryByRole("alert")).toBeNull();
    expect(document.body.textContent).not.toContain(uri);
    expect(
      Array.from(
        document.querySelectorAll("input"),
        (input) => input.value,
      ).join(" "),
    ).not.toContain(uri);
    let submitted: string | undefined;
    postMock.mockImplementationOnce(async (_url, body) => {
      submitted = body.credential.totp;
      return { data: { credential_id: "cred-replacement", name: body.name } };
    });
    fireEvent.click(save);
    await waitFor(() => expect(submitted).toBe(uri));
  }, 10_000);

  it("shows enterprise-required feedback inline without a destructive toast", async () => {
    postMock.mockRejectedValueOnce(
      axiosErrorWithDetail({
        error_code: "authenticator_feature_restricted",
        message: "Enterprise plan required.",
        vendor: "unknown",
      }),
    );

    await fillAuthenticatorCredential("unknown://activate?data=abc");

    fireEvent.click(screen.getByRole("button", { name: "Add login" }));
    await waitFor(() => {
      expect(
        screen.getByText(
          "This authenticator requires a Skyvern enterprise plan.",
        ),
      ).toBeTruthy();
    });
    expect(toastMock).not.toHaveBeenCalled();
  }, 10_000);
});

describe("CredentialsModal email forwarding", () => {
  it("mints after selecting Email on a saved credential without 2FA and keeps Update disabled until applied", async () => {
    installEmailCredentialHooks();
    const newAddress = {
      forwarding_address_id: "fea_new",
      organization_id: "org_1",
      email_config_id: "emc_1",
      email_address: "new-forwarding@example.test",
      org_slug: "acme",
      match_mode: "dedicated",
      credential_id: "real-cred-id",
      sender_allowlist: null,
      status: "active",
      last_received_at: null,
      has_pending_confirmation: false,
      created_at: "2026-10-01T00:00:00Z",
      modified_at: "2026-10-01T00:00:00Z",
    };
    let addressReads = 0;
    let releaseRefetch!: () => void;
    let signalRefetch!: () => void;
    const refetchGate = new Promise<void>((resolve) => {
      releaseRefetch = resolve;
    });
    const refetchStarted = new Promise<void>((resolve) => {
      signalRefetch = resolve;
    });
    getMock.mockImplementation(async (url: string) => {
      if (url.endsWith("/availability")) return { data: { available: true } };
      if (url.endsWith("/addresses") && ++addressReads > 1) {
        signalRefetch();
        await refetchGate;
      }
      return { data: [] };
    });
    postMock.mockImplementation(async (url: string) =>
      url === "/email-forwarding/addresses/managed"
        ? { data: newAddress }
        : { data: { credential_id: "real-cred-id", name: "Acme Login" } },
    );

    renderEditPasswordCredentialsModal(
      editingPasswordCredential,
      undefined,
      undefined,
      undefined,
      adminPermissions,
      true,
    );
    const update = await screen.findByRole("button", { name: "Save changes" });

    chooseMethod("Email");
    fireEvent.click(
      await screen.findByRole("button", {
        name: "Generate a Skyvern forwarding address",
      }),
    );
    await waitFor(() =>
      expect(postMock).toHaveBeenCalledWith(
        "/email-forwarding/addresses/managed",
        expect.objectContaining({ credential_id: "real-cred-id" }),
      ),
    );
    await refetchStarted;

    expect((update as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getAllByDisplayValue("user@example.com")).toHaveLength(2);
    fireEvent.change(screen.getAllByDisplayValue("user@example.com")[0]!, {
      target: { value: "renamed@example.test" },
    });

    releaseRefetch();
    expect(
      await screen.findByDisplayValue("renamed@example.test"),
    ).toBeTruthy();
    await waitFor(() =>
      expect(screen.getByDisplayValue(newAddress.email_address)).toBeTruthy(),
    );
    expect((update as HTMLButtonElement).disabled).toBe(false);
    fireEvent.click(update);

    await waitFor(() =>
      expect(postMock).toHaveBeenCalledWith(
        "/credentials/real-cred-id/update",
        expect.objectContaining({
          credential: expect.objectContaining({
            username: "renamed@example.test",
            totp_identifier: newAddress.email_address,
          }),
        }),
      ),
    );
  });
});

describe("CredentialsModal edit-mode inline test", () => {
  it("uses Member cleanup without interrupting save when cleanup returns 404", async () => {
    // 1st POST: startTest's /credentials/test-login. 2nd POST: the real
    // credential's /credentials/{id}/update once Save is clicked.
    postMock
      .mockResolvedValueOnce({
        data: { credential_id: "temp-cred-id", workflow_run_id: "wr-1" },
      })
      .mockResolvedValueOnce({
        data: { credential_id: "real-cred-id", name: "Acme Login" },
      });
    getMock.mockResolvedValueOnce({
      data: {
        status: "completed",
        browser_profile_id: "new-profile-id",
        tested_url: "https://example.com/login",
      },
    });
    patchMock.mockResolvedValue({ data: {} });
    deleteMock.mockRejectedValueOnce(
      axiosErrorWithDetail("Credential not found", 404),
    );
    const warning = vi.spyOn(console, "warn").mockImplementation(() => {});

    renderEditPasswordCredentialsModal(
      editingPasswordCredential,
      undefined,
      undefined,
      undefined,
      memberPermissions,
    );

    const passwordInput = document.querySelector('input[type="password"]');
    expect(passwordInput).toBeTruthy();
    fireEvent.change(passwordInput as HTMLInputElement, {
      target: { value: "rotated-password" },
    });

    fireEvent.click(screen.getByRole("button", { name: "Test" }));

    // Real 3s poll delay inside the component — wait for the button label
    // to flip once testStatus reaches "completed".
    await waitFor(
      () => {
        expect(screen.getByRole("button", { name: "Retest" })).toBeTruthy();
      },
      { timeout: 8000 },
    );

    // Uncheck "Save browser session" after the test completed — the checkbox
    // has no side effect on testStatus/testCredentialId, so this must not be
    // able to skip cleanup of the now-orphaned temp credential.
    fireEvent.click(screen.getByLabelText("Stay signed in between runs"));

    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));

    await waitFor(() => {
      expect(deleteMock).toHaveBeenCalledWith(
        "/credentials/temp-cred-id/temporary",
      );
    });
    expect(warning).toHaveBeenCalledWith(
      "Credential cleanup returned 404; it may already be gone or no longer be eligible for cleanup.",
    );
    await waitFor(() => {
      expect(postMock).toHaveBeenCalledWith(
        "/credentials/real-cred-id/update",
        expect.objectContaining({
          credential: expect.objectContaining({
            password: "rotated-password",
          }),
        }),
      );
    });

    // The bug this guards against: the old code renamed the throwaway temp
    // credential in place of updating the real one. renameCredentialMutation
    // is the only path that PATCHes a credential by the *temp* id — assert
    // it never fired.
    for (const call of patchMock.mock.calls) {
      expect(call[0]).not.toBe("/credentials/temp-cred-id");
    }
  }, 15_000);

  it("shows only the partial-save toast, not a success toast, when the metadata PATCH fails", async () => {
    postMock.mockResolvedValueOnce({
      data: { credential_id: "real-cred-id", name: "Acme Login" },
    });
    patchMock.mockRejectedValueOnce(new Error("patch failed"));

    renderEditPasswordCredentialsModal();

    fireEvent.change(
      document.querySelector('input[type="password"]') as HTMLInputElement,
      { target: { value: "rotated-password" } },
    );
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));

    await waitFor(() => {
      expect(patchMock).toHaveBeenCalled();
    });
    await waitFor(() => {
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({
          title: "Partial save",
          // Flag-off the PATCH omits browser profile / IP, so the copy names
          // login instructions and sequential settings only — byte-identical
          // to the flag-off partial-save message.
          description:
            "Credential updated, but login instructions and sequential settings could not be saved. Please try editing again.",
        }),
      );
    });
    expect(toastMock).not.toHaveBeenCalledWith(
      expect.objectContaining({ title: "Credential updated" }),
    );
  }, 15_000);
});

describe("CredentialsModal edit-mode save callback", () => {
  it("reports the edited credential to onCredentialCreated", async () => {
    postMock.mockResolvedValueOnce({
      data: { credential_id: "real-cred-id", name: "Acme Login" },
    });
    patchMock.mockResolvedValue({ data: {} });
    const onCredentialCreated = vi.fn();
    renderEditPasswordCredentialsModal(
      editingPasswordCredential,
      undefined,
      onCredentialCreated,
    );

    fireEvent.change(screen.getByDisplayValue("user@example.com"), {
      target: { value: "renamed@example.com" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));

    await waitFor(() =>
      expect(onCredentialCreated).toHaveBeenCalledWith(
        "real-cred-id",
        "Acme Login",
      ),
    );
  }, 10_000);
});

describe("CredentialsModal edit-mode password preservation", () => {
  const noPasswordLabel = "This login has no password";

  it("preserves untouched passwords and stored setup keys when editing a login", async () => {
    installEmailCredentialHooks();
    getMock.mockResolvedValue({ data: [] });
    patchMock.mockResolvedValue({ data: {} });
    for (const [saved, selected, expectedKey] of [
      ["none", "none", null],
      ["email", "email", undefined],
      ["text", "text", undefined],
      ["text", "email", null],
      ["authenticator", "authenticator", "JBSWY3DPEHPK3PXP"],
    ] as const) {
      postMock
        .mockClear()
        .mockResolvedValueOnce({ data: editingPasswordCredential });
      const view = renderEditPasswordCredentialsModal({
        ...editingPasswordCredential,
        credential: {
          username: "user@example.com",
          totp_type: saved,
          totp_identifier:
            saved === "email"
              ? "ops@example.com"
              : saved === "text"
                ? "+15551234567"
                : null,
          has_totp: saved !== "none",
        },
      });
      fireEvent.change(screen.getByLabelText("Username or email"), {
        target: { value: "ops@example.com" },
      });
      if (selected !== saved) chooseMethod("Email");
      if (expectedKey) {
        fireEvent.change(screen.getByLabelText("Setup key"), {
          target: { value: expectedKey },
        });
      }
      fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
      if (selected !== saved) {
        fireEvent.click(await screen.findByRole("button", { name: "Replace" }));
      }

      await waitFor(() =>
        expect(postMock.mock.calls[0]?.[0]).toBe(
          "/credentials/real-cred-id/update",
        ),
      );
      const submitted = postMock.mock.calls[0]?.[1].credential;
      expect(submitted).toMatchObject({
        username: "ops@example.com",
        totp_type: selected,
      });
      expect(submitted).not.toHaveProperty("password");
      if (expectedKey === undefined) {
        expect(submitted).not.toHaveProperty("totp");
      } else {
        expect(submitted).toHaveProperty("totp", expectedKey);
      }
      view.unmount();
    }
  }, 10_000);

  it("sends an empty password only when the no-password box is checked", async () => {
    postMock.mockResolvedValueOnce({
      data: { credential_id: "real-cred-id", name: "Acme Login" },
    });
    patchMock.mockResolvedValue({ data: {} });
    renderEditPasswordCredentialsModal();

    fireEvent.click(screen.getByRole("button", { name: "Replace" }));
    fireEvent.click(screen.getByRole("checkbox", { name: noPasswordLabel }));
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));

    await waitFor(() => {
      expect(postMock).toHaveBeenCalledWith(
        "/credentials/real-cred-id/update",
        expect.objectContaining({
          credential: expect.objectContaining({ password: "" }),
        }),
      );
    });
  }, 10_000);

  it("still sends a re-entered password on the overwrite", async () => {
    postMock.mockResolvedValueOnce({
      data: { credential_id: "real-cred-id", name: "Acme Login" },
    });
    patchMock.mockResolvedValue({ data: {} });
    renderEditPasswordCredentialsModal();

    fireEvent.change(screen.getByLabelText("Password"), {
      target: { value: "rotated-password" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));

    await waitFor(() => {
      expect(postMock).toHaveBeenCalledWith(
        "/credentials/real-cred-id/update",
        expect.objectContaining({
          credential: expect.objectContaining({
            password: "rotated-password",
          }),
        }),
      );
    });
  }, 10_000);

  it("hides the no-password box until the password field receives focus", () => {
    renderEditPasswordCredentialsModal();

    expect(
      screen.queryByRole("checkbox", { name: noPasswordLabel }),
    ).toBeNull();

    fireEvent.focus(screen.getByLabelText("Password"));
    expect(
      screen.getByRole("checkbox", { name: noPasswordLabel }),
    ).toBeTruthy();
  });
});

describe("CredentialsModal password-less inline test", () => {
  it("enables Test on a create-mode credential with no password", async () => {
    renderPasswordCredentialsModal();

    await waitFor(() => {
      expect(screen.getByLabelText("Name for this login")).toBeTruthy();
    });
    const usernameInput = screen.getByLabelText("Username or email");
    fireEvent.change(usernameInput as HTMLInputElement, {
      target: { value: "user@example.com" },
    });
    fireEvent.click(screen.getByLabelText("Stay signed in between runs"));
    const signIn = screen.getByLabelText(/Sign-in page/) as HTMLInputElement;
    expect(signIn.labels?.[0]?.textContent).toContain("*");
    fireEvent.change(signIn, {
      target: { value: "https://example.com/login" },
    });

    const testButton = screen.getByRole("button", {
      name: "Test",
    }) as HTMLButtonElement;
    expect(testButton.disabled).toBe(false);

    postMock.mockResolvedValueOnce({
      data: { credential_id: "temp-cred-id", workflow_run_id: "wr-1" },
    });
    fireEvent.click(testButton);
    await waitFor(() => {
      expect(postMock).toHaveBeenCalledWith(
        "/credentials/test-login",
        expect.objectContaining({
          username: "user@example.com",
          password: "",
        }),
      );
    });
  }, 10_000);

  it("keeps Test disabled in edit mode until the password is entered or declared absent", async () => {
    renderEditPasswordCredentialsModal();
    fireEvent.change(screen.getByLabelText("Username or email"), {
      target: { value: "ops@example.com" },
    });
    fireEvent.focus(screen.getByLabelText("Password"));
    const testButton = screen.getByRole("button", {
      name: "Test",
    }) as HTMLButtonElement;
    // Blank here means "keep the stored password", which the inline test cannot read.
    expect(testButton.disabled).toBe(true);

    fireEvent.click(
      screen.getByRole("checkbox", { name: "This login has no password" }),
    );
    expect(
      (screen.getByRole("button", { name: "Test" }) as HTMLButtonElement)
        .disabled,
    ).toBe(false);
  });
});

describe("CredentialsModal browser-memory profile section (flag on)", () => {
  beforeEach(() => {
    useFeatureFlagMock.mockImplementation(
      (flag?: string) => flag === "browser_memory_v1",
    );
  });
  afterEach(() => {
    useFeatureFlagMock.mockImplementation(() => false);
  });

  it("shows both browser settings checked on create without a profile selector", () => {
    renderPasswordCredentialsModal();
    for (const name of [
      "Stay signed in between runs",
      "Keep the same IP address",
    ]) {
      expect(
        screen.getByRole("checkbox", { name }).getAttribute("aria-checked"),
      ).toBe("true");
    }
    expect(
      screen.queryByRole("combobox", { name: "Browser profile" }),
    ).toBeNull();
  });

  it("create mode defaults the visible IP pin on and preserves opt-outs as the flag resolves", async () => {
    for (const initialFlag of [false, true, undefined]) {
      for (const optOutOfPin of [false, true]) {
        useFeatureFlagMock.mockReturnValue(initialFlag);
        let submitted: Record<string, unknown> | undefined;
        let saved = false;
        postMock.mockImplementationOnce(async (_url: string, body) => {
          submitted = body;
          return { data: { credential_id: "c1", name: "credentials" } };
        });
        const view = renderPasswordCredentialsModal(undefined, vi.fn(), () => {
          saved = true;
        });
        await screen.findByLabelText("Name for this login");

        const pin = screen.getByRole("checkbox", {
          name: "Keep the same IP address",
        });
        expect(pin.getAttribute("aria-checked")).toBe("true");
        if (optOutOfPin) fireEvent.click(pin);

        if (initialFlag === undefined) {
          useFeatureFlagMock.mockReturnValue(true);
        }
        const usernameInput = screen.getByLabelText("Username or email");
        fireEvent.change(usernameInput as HTMLInputElement, {
          target: { value: "user@example.com" },
        });
        fireEvent.change(
          document.querySelector('input[type="password"]') as HTMLInputElement,
          { target: { value: "password" } },
        );
        const flagEnabled = initialFlag !== false;

        expect(
          screen
            .getByRole("checkbox", {
              name: "Keep the same IP address",
            })
            .getAttribute("aria-checked"),
        ).toBe(String(!optOutOfPin));
        if (flagEnabled) {
          expect(
            screen.queryByRole("checkbox", {
              name: "Use a consistent IP address",
            }),
          ).toBeNull();
          fireEvent.click(
            screen.getByRole("checkbox", {
              name: "Stay signed in between runs",
            }),
          );
        }
        fireEvent.click(screen.getByRole("button", { name: "Add login" }));
        await waitFor(() => expect(saved).toBe(true));
        expect(submitted).toMatchObject({
          proxy_location: optOutOfPin
            ? null
            : PINNED_RESIDENTIAL_ISP_PROXY_LOCATION,
          pin_saved_session_ip: !optOutOfPin,
        });
        if (flagEnabled) {
          expect(submitted).toMatchObject({
            browser_profile_id: null,
            auto_profile_disabled: true,
          });
        }
        view.unmount();
      }
    }
  }, 10_000);

  it("edit mode shows the attached browser profile", async () => {
    getMock.mockImplementation((url: string) =>
      url.includes("/browser_profiles/")
        ? Promise.resolve({
            data: {
              browser_profile_id: "existing-profile-id",
              name: "Saved login",
              is_managed: false,
              linked_credential_name: "Acme Login",
            },
          })
        : Promise.resolve({ data: [] }),
    );
    renderEditPasswordCredentialsModal();
    await waitFor(() =>
      expect(
        screen.getByRole("combobox", { name: "Browser profile" }).textContent,
      ).toContain("Saved login"),
    );
    const name = "Help: Stay signed in between runs";
    const help = screen.getByRole("button", { name });
    const dialog = screen.getByRole("dialog");
    fireEvent.pointerDown(help, { pointerType: "touch" });
    fireEvent.pointerUp(help, { pointerType: "touch" });
    fireEvent.click(help);
    const note = await screen.findByRole("dialog", { name });
    expect(dialog.contains(note)).toBe(true);
    expect(
      document.getElementById(help.getAttribute("aria-describedby")!)
        ?.textContent,
    ).toBe(note.textContent);
    expect(note.textContent).toContain(
      "When this is off, a linked browser profile stays linked but is not used or updated.",
    );
    expect(
      screen
        .getByLabelText("Stay signed in between runs")
        .getAttribute("aria-checked"),
    ).toBe("true");
    fireEvent.click(help);
    expect(screen.queryByRole("dialog", { name })).toBeNull();
    fireEvent.click(screen.getByLabelText("Stay signed in between runs"));
    const automatic = openMenu("Browser profile").getByRole("option", {
      name: "Automatic",
    });
    fireEvent.keyDown(automatic, { key: "Enter" });
    patchMock.mockResolvedValueOnce({ data: editingPasswordCredential });
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() =>
      expect(patchMock.mock.calls[0]?.[1]).toMatchObject({
        auto_profile_disabled: true,
        browser_profile_id: null,
      }),
    );
  });

  it("edit mode persists opting back in without unlinking the profile", async () => {
    patchMock.mockResolvedValueOnce({
      data: {
        ...editingPasswordCredential,
        auto_profile_disabled: false,
      },
    });
    const view = renderEditPasswordCredentialsModal({
      ...editingPasswordCredential,
      auto_profile_disabled: true,
    });
    const optOut = screen.getByRole("checkbox", {
      name: "Stay signed in between runs",
    });
    expect(optOut.getAttribute("data-state")).toBe("unchecked");
    fireEvent.click(optOut);
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));

    await waitFor(() => {
      expect(patchMock).toHaveBeenCalledWith(
        "/credentials/real-cred-id",
        expect.objectContaining({
          auto_profile_disabled: false,
          browser_profile_id: "existing-profile-id",
        }),
      );
    });

    view.unmount();
    renderEditPasswordCredentialsModal({
      ...editingPasswordCredential,
      auto_profile_disabled: false,
    });

    expect(
      screen
        .getByRole("checkbox", {
          name: "Stay signed in between runs",
        })
        .getAttribute("data-state"),
    ).toBe("checked");
  });

  it("keeps the proxy IP-pin UI for card credentials under the flag", async () => {
    const queryClient = new QueryClient({
      defaultOptions: {
        queries: { retry: false },
        mutations: { retry: false },
      },
    });
    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>
          <CredentialsModal
            isOpen
            onOpenChange={vi.fn()}
            overrideType={CredentialModalTypes.CREDIT_CARD}
          />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(await screen.findByLabelText("Name for this card")).toBeTruthy();
    expect(
      screen
        .getByLabelText("Keep the same IP address")
        .getAttribute("aria-checked"),
    ).toBe("false");
    expect(screen.queryByLabelText("Stay signed in between runs")).toBeNull();
  });

  const pinnedEditCredential: CredentialApiResponse = {
    ...editingPasswordCredential,
    proxy_session_id: "psi_9f8a7b6c5d4e3f2a1b",
    pin_saved_session_ip: true,
  };

  function renderEditModalFor(cred: CredentialApiResponse) {
    getMock.mockImplementation((url: string) =>
      url.includes("/browser_profiles/")
        ? Promise.resolve({
            data: {
              browser_profile_id: "existing-profile-id",
              name: "Saved login",
              is_managed: false,
              linked_credential_name: "Acme Login",
            },
          })
        : Promise.resolve({ data: [] }),
    );
    const queryClient = new QueryClient({
      defaultOptions: {
        queries: { retry: false },
        mutations: { retry: false },
      },
    });
    return render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>
          <CredentialsModal
            isOpen
            onOpenChange={vi.fn()}
            overrideType={CredentialModalTypes.PASSWORD}
            editingCredential={cred}
            onStartBackgroundTest={vi.fn()}
          />
        </MemoryRouter>
      </QueryClientProvider>,
    );
  }

  it("offers a change when a session is pinned", () => {
    const view = renderEditModalFor(pinnedEditCredential);
    expect(screen.getByText("IP session psi_9f8a7b…")).toBeTruthy();
    view.unmount();
    useFeatureFlagMock.mockReturnValue(false);
    renderEditModalFor(pinnedEditCredential);
    expect(screen.getByText("IP session psi...1b")).toBeTruthy();
    expect(
      screen.getByRole("button", { name: "Get a new address" }),
    ).toBeTruthy();
  });

  it("Rotating the IP sends rotate_proxy_session_id on save", async () => {
    patchMock.mockResolvedValueOnce({
      data: { credential_id: "real-cred-id", name: "Acme Login" },
    });
    renderEditModalFor(pinnedEditCredential);

    await waitFor(() => {
      expect(
        screen.getByRole("button", { name: "Get a new address" }),
      ).toBeTruthy();
    });
    fireEvent.click(screen.getByRole("button", { name: "Get a new address" }));
    expect(screen.getByText("New address after you save")).toBeTruthy();
    expect(screen.queryByText(/IP session /)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() => {
      expect(patchMock).toHaveBeenCalledWith(
        "/credentials/real-cred-id",
        expect.objectContaining({ rotate_proxy_session_id: true }),
      );
    });
  }, 10_000);
});

describe("CredentialsModal copilot-context tested_url default", () => {
  function renderEmberPasswordModal(opts: {
    onCredentialCreated?: (id: string, name?: string) => void;
  }) {
    const queryClient = new QueryClient({
      defaultOptions: {
        queries: { retry: false },
        mutations: { retry: false },
      },
    });
    return render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>
          <CredentialsModal
            isOpen
            onOpenChange={vi.fn()}
            overrideType={CredentialModalTypes.PASSWORD}
            onCredentialCreated={opts.onCredentialCreated}
          />
        </MemoryRouter>
      </QueryClientProvider>,
    );
  }

  async function fillUsername() {
    await waitFor(() => {
      expect(screen.getByLabelText("Name for this login")).toBeTruthy();
    });
    const usernameInput = screen.getByLabelText("Username or email");
    expect(usernameInput).toBeTruthy();
    fireEvent.change(usernameInput as HTMLInputElement, {
      target: { value: "user@example.com" },
    });
  }

  async function fillUsernameAndPassword() {
    await fillUsername();
    const passwordInput = document.querySelector('input[type="password"]');
    expect(passwordInput).toBeTruthy();
    fireEvent.change(passwordInput as HTMLInputElement, {
      target: { value: "password" },
    });
  }

  it("saves a password-less credential when the password is left empty", async () => {
    postMock.mockResolvedValueOnce({
      data: { credential_id: "cred-z", name: "credentials" },
    });
    const onCredentialCreated = vi.fn();
    renderEmberPasswordModal({ onCredentialCreated });
    await fillUsername();
    fireEvent.click(screen.getByRole("button", { name: "Add login" }));
    await waitFor(() =>
      expect(postMock).toHaveBeenCalledWith(
        "/credentials",
        expect.objectContaining({
          credential: expect.objectContaining({
            username: "user@example.com",
            password: "",
          }),
        }),
      ),
    );
    expect(onCredentialCreated).toHaveBeenCalledWith("cred-z", "credentials");
  }, 10_000);

  it("saves when Enter is pressed in the password field", async () => {
    postMock.mockResolvedValueOnce({
      data: { credential_id: "cred-e", name: "credentials" },
    });
    const onCredentialCreated = vi.fn();
    credentialList.data = undefined;
    renderEmberPasswordModal({ onCredentialCreated });
    await fillUsernameAndPassword();
    const save = screen.getByRole("button", {
      name: "Add login",
    }) as HTMLButtonElement;
    expect(save.disabled).toBe(true);
    const name = screen.getByLabelText("Name for this login");
    fireEvent.change(name, { target: { value: "Vendor portal" } });
    expect(save.disabled).toBe(false);
    credentialList.data = [{ name: "credentials" }];
    fireEvent.change(name, { target: { value: "" } });
    expect(save.disabled).toBe(false);
    fireEvent.keyDown(
      document.querySelector('input[type="password"]') as HTMLInputElement,
      { key: "Enter" },
    );
    await waitFor(() =>
      expect(onCredentialCreated).toHaveBeenCalledWith("cred-e", "credentials"),
    );
    expect(postMock.mock.calls[0]?.[1].name).toBe("credentials_1");
  }, 10_000);

  it("sends no tested_url when defaultTestUrl is absent (modal from elsewhere)", async () => {
    postMock.mockResolvedValueOnce({
      data: { credential_id: "cred-y", name: "credentials" },
    });
    const onCredentialCreated = vi.fn();
    renderEmberPasswordModal({ onCredentialCreated });
    await fillUsernameAndPassword();
    fireEvent.click(screen.getByRole("button", { name: "Add login" }));
    await waitFor(() =>
      expect(onCredentialCreated).toHaveBeenCalledWith("cred-y", "credentials"),
    );
    expect(patchMock).not.toHaveBeenCalled();
  }, 10_000);
});

describe("CredentialsModal run-sequentially toggle", () => {
  const sequentialLabel = "One run at a time";

  function renderEditModalFor(
    cred: CredentialApiResponse,
    onOpenChange = vi.fn(),
  ) {
    const queryClient = new QueryClient({
      defaultOptions: {
        queries: { retry: false },
        mutations: { retry: false },
      },
    });
    return render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>
          <CredentialsModal
            isOpen
            onOpenChange={onOpenChange}
            overrideType={CredentialModalTypes.PASSWORD}
            editingCredential={cred}
            onStartBackgroundTest={vi.fn()}
          />
        </MemoryRouter>
      </QueryClientProvider>,
    );
  }

  it("explains which runs wait and which fail without dismissing the login", async () => {
    const onOpenChange = vi.fn();
    renderEditModalFor(editingPasswordCredential, onOpenChange);
    const name = "Help: One run at a time";
    const help = await screen.findByRole("button", { name });
    const description =
      /Other runs with this login wait their turn.*Runs started inside another agent fail instead of waiting/;
    act(() => help.focus());
    expect((await screen.findByRole("tooltip")).textContent).toMatch(
      description,
    );
    fireEvent.keyDown(help, { key: "Escape" });
    expect(onOpenChange.mock.calls).toHaveLength(0);
    await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());
    act(() => screen.getByLabelText("Username or email").focus());
    fireEvent.pointerMove(help, { pointerType: "mouse" });
    expect((await screen.findByRole("tooltip")).textContent).toMatch(
      description,
    );
    fireEvent.pointerDown(help);
    act(() => help.focus());
    fireEvent.pointerUp(help);
    fireEvent.click(help);
    expect((await screen.findByRole("dialog", { name })).textContent).toMatch(
      description,
    );
    expect(onOpenChange.mock.calls).toHaveLength(0);
    fireEvent.keyDown(help, { key: "Escape" });
    expect(screen.queryByRole("dialog", { name })).toBeNull();
    expect(screen.queryByRole("tooltip")).toBeNull();
    expect(onOpenChange.mock.calls).toHaveLength(0);
    for (const outside of [
      screen.getByLabelText("Username or email"),
      document.body,
    ]) {
      fireEvent.click(help);
      await screen.findByRole("dialog", { name });
      fireEvent.pointerDown(outside);
      await waitFor(() =>
        expect(screen.queryByRole("dialog", { name })).toBeNull(),
      );
      expect(onOpenChange.mock.calls).toHaveLength(0);
    }
  });

  it("reflects run_sequentially=true as a checked toggle (readback)", async () => {
    renderEditModalFor({
      ...editingPasswordCredential,
      run_sequentially: true,
    });
    const toggle = await screen.findByLabelText(sequentialLabel);
    expect(toggle.getAttribute("aria-checked")).toBe("true");
  });

  it("persists run_sequentially via PATCH and shows success on a toggle-only edit", async () => {
    patchMock.mockResolvedValueOnce({
      data: { credential_id: "real-cred-id", name: "Acme Login" },
    });
    renderEditModalFor(editingPasswordCredential);
    const toggle = await screen.findByLabelText(sequentialLabel);
    fireEvent.click(toggle);
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));

    await waitFor(() => {
      expect(patchMock).toHaveBeenCalledWith(
        "/credentials/real-cred-id",
        expect.objectContaining({ run_sequentially: true }),
      );
    });
    await waitFor(() => {
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({ title: "Credential saved" }),
      );
    });
  }, 10_000);

  it("shows the extra sites and saves an edit with the sites it started from", async () => {
    patchMock.mockResolvedValueOnce({
      data: { credential_id: "real-cred-id", name: "Acme Login" },
    });
    renderEditModalFor({
      ...editingPasswordCredential,
      tested_url: "https://a.example.com/login",
      extra_site_urls: ["https://b.example.com/login"],
    });
    const sites = (await screen.findByLabelText(
      "Also allowed on",
    )) as HTMLInputElement;
    expect(sites.value).toBe("https://b.example.com/login");
    fireEvent.click(
      screen.getByRole("button", { name: "Allow another website" }),
    );
    fireEvent.paste(screen.getAllByLabelText("Also allowed on")[1]!, {
      clipboardData: {
        getData: () =>
          "https://c.example.com/login\r\n https://portal.example.com/login \n",
      },
    });
    expect(screen.getAllByLabelText("Also allowed on")).toHaveLength(3);
    expect(
      screen.getByDisplayValue("https://portal.example.com/login"),
    ).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));

    await waitFor(() => {
      expect(patchMock).toHaveBeenCalledWith(
        "/credentials/real-cred-id",
        expect.objectContaining({
          extra_site_urls: [
            "https://b.example.com/login",
            "https://c.example.com/login",
            "https://portal.example.com/login",
          ],
          expected_site_urls: [
            "https://a.example.com/login",
            "https://b.example.com/login",
          ],
        }),
      );
    });
  }, 10_000);

  it("saves a login page URL change made on its own", async () => {
    patchMock.mockResolvedValueOnce({
      data: { credential_id: "real-cred-id", name: "Acme Login" },
    });
    renderEditModalFor({
      ...editingPasswordCredential,
      tested_url: "https://a.example.com/login",
      extra_site_urls: ["https://b.example.com/login"],
    });
    fireEvent.change(
      await screen.findByDisplayValue("https://a.example.com/login"),
      { target: { value: "https://c.example.com/login" } },
    );
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));

    await waitFor(() => {
      expect(patchMock).toHaveBeenCalledWith(
        "/credentials/real-cred-id",
        expect.objectContaining({
          tested_url: "https://c.example.com/login",
          expected_site_urls: [
            "https://a.example.com/login",
            "https://b.example.com/login",
          ],
        }),
      );
    });
  }, 10_000);

  it("leaves the extra sites of a connected-vault login to that vault", async () => {
    renderEditModalFor({
      ...editingPasswordCredential,
      vault_type: "onepassword",
      tested_url: "https://a.example.com/login",
      extra_site_urls: ["https://portal.example.com/login"],
    });

    const sites = (await screen.findByLabelText(
      "Also allowed on",
    )) as HTMLInputElement;
    expect(sites.disabled).toBe(true);
    const allow = screen.getByRole("button", { name: "Allow another website" });
    expect(allow.getAttribute("aria-disabled")).toBe("true");
    fireEvent.click(allow);
    expect(screen.getAllByLabelText("Also allowed on")).toHaveLength(1);
    expect(screen.queryByRole("button", { name: "Remove" })).toBeNull();
  }, 10_000);

  it("surfaces the save failure and shows no success toast when the PATCH rejects", async () => {
    patchMock.mockRejectedValueOnce(axiosErrorWithDetail("nope"));
    renderEditModalFor(editingPasswordCredential);
    const toggle = await screen.findByLabelText(sequentialLabel);
    fireEvent.click(toggle);
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));

    await waitFor(() => {
      expect(patchMock).toHaveBeenCalledWith(
        "/credentials/real-cred-id",
        expect.objectContaining({ run_sequentially: true }),
      );
    });
    expect(toastMock).not.toHaveBeenCalledWith(
      expect.objectContaining({ title: "Credential saved" }),
    );
  }, 10_000);
});

describe("CredentialsModal save-browser-session toggle", () => {
  const saveSessionLabel = "Stay signed in between runs";

  const noIntentNoSession: CredentialApiResponse = {
    ...editingPasswordCredential,
    browser_profile_id: null,
    save_browser_session_intent: false,
  };
  const intentWithoutSession: CredentialApiResponse = {
    ...editingPasswordCredential,
    browser_profile_id: null,
    save_browser_session_intent: true,
  };

  it("persists the intent via PATCH when the checkbox is the only change", async () => {
    patchMock.mockResolvedValueOnce({
      data: { credential_id: "real-cred-id", name: "Acme Login" },
    });
    renderEditPasswordCredentialsModal(noIntentNoSession);
    fireEvent.click(await screen.findByLabelText(saveSessionLabel));
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));

    await waitFor(() => {
      expect(patchMock).toHaveBeenCalledWith(
        "/credentials/real-cred-id",
        expect.objectContaining({ save_browser_session_intent: true }),
      );
    });
    await waitFor(() => {
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({ title: "Credential saved" }),
      );
    });
  }, 10_000);

  it("persists the cleared intent when the checkbox is unticked", async () => {
    patchMock.mockResolvedValueOnce({
      data: { credential_id: "real-cred-id", name: "Acme Login" },
    });
    renderEditPasswordCredentialsModal({
      ...intentWithoutSession,
      user_context: "Sign in first",
    });
    const checkbox = await screen.findByLabelText(saveSessionLabel);
    expect(checkbox.getAttribute("aria-checked")).toBe("true");
    fireEvent.change(screen.getByLabelText("Login instructions (optional)"), {
      target: { value: "" },
    });
    fireEvent.click(checkbox);
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));

    await waitFor(() => {
      expect(patchMock).toHaveBeenCalledWith(
        "/credentials/real-cred-id",
        expect.objectContaining({ save_browser_session_intent: false }),
      );
    });
    expect(patchMock.mock.calls[0]?.[1]).not.toHaveProperty("user_context");
  }, 10_000);

  it("tells the user a ticked box alone has not saved a session", async () => {
    renderEditPasswordCredentialsModal(intentWithoutSession);
    await screen.findByLabelText(saveSessionLabel);
    expect(screen.getByText(/No session is saved yet/i)).toBeTruthy();

    cleanup();
    renderEditPasswordCredentialsModal(editingPasswordCredential);
    await screen.findByLabelText(saveSessionLabel);
    expect(screen.queryByText(/No session is saved yet/i)).toBeNull();
    patchMock.mockResolvedValueOnce({ data: editingPasswordCredential });
    fireEvent.change(screen.getByLabelText("Login instructions (optional)"), {
      target: { value: "  Sign in first  " },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() =>
      expect(patchMock.mock.calls[0]).toEqual([
        "/credentials/real-cred-id",
        {
          name: editingPasswordCredential.name,
          user_context: "Sign in first",
        },
      ]),
    );
    expect(postMock.mock.calls).toHaveLength(0);
  }, 10_000);

  // A saved profile ticks the box even with the intent flag unset, so the change
  // check has to compare against that same hydrated value or every bare Update
  // would issue a no-op PATCH.
  it("sends no request for an untouched session or emptied instructions", async () => {
    for (const clearInstructions of [false, true]) {
      const view = renderEditPasswordCredentialsModal({
        ...editingPasswordCredential,
        save_browser_session_intent: false,
        user_context: "Sign in first",
      });
      const checkbox = await screen.findByLabelText(saveSessionLabel);
      expect(checkbox.getAttribute("aria-checked")).toBe("true");
      if (clearInstructions) {
        fireEvent.change(
          screen.getByLabelText("Login instructions (optional)"),
          {
            target: { value: "   " },
          },
        );
      }
      fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
      expect(screen.queryByDisplayValue("user@example.com")).toBeNull();
      expect(toastMock).not.toHaveBeenCalled();
      expect(patchMock).not.toHaveBeenCalled();
      expect(postMock).not.toHaveBeenCalled();
      view.unmount();
    }
  }, 10_000);
});

describe("CredentialsModal record-browser defaults", () => {
  function renderRecordingModal(opts: {
    overrideType?: (typeof CredentialModalTypes)[keyof typeof CredentialModalTypes];
    defaultTotpType?: "authenticator" | "email";
    heading?: string;
    editingCredential?: CredentialApiResponse;
  }) {
    const queryClient = new QueryClient({
      defaultOptions: {
        queries: { retry: false },
        mutations: { retry: false },
      },
    });
    return render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>
          <CredentialsModal
            isOpen
            onOpenChange={vi.fn()}
            overrideType={opts.overrideType ?? CredentialModalTypes.PASSWORD}
            defaultTotpType={opts.defaultTotpType}
            heading={opts.heading}
            editingCredential={opts.editingCredential}
          />
        </MemoryRouter>
      </QueryClientProvider>,
    );
  }

  it("uses the supplied heading and opens 2FA on the authenticator method", async () => {
    renderRecordingModal({
      defaultTotpType: "authenticator",
      heading: "Add Two-Factor Authentication",
    });

    expect(
      await screen.findByRole("heading", {
        name: "Add Two-Factor Authentication",
      }),
    ).toBeTruthy();
    const menu = openMenu();
    const app = menu.getByRole("option", { name: "Authenticator app" });
    await waitFor(() => expect(document.activeElement).toBe(app));
    expect(app.getAttribute("aria-selected")).toBe("true");
    fireEvent.keyDown(app, { key: "ArrowDown" });
    const email = menu.getByRole("option", { name: "Email" });
    await waitFor(() => expect(document.activeElement).toBe(email));
    fireEvent.keyDown(email, { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("listbox")).toBeNull());
    const dialog = screen.getByRole("dialog");
    expect(screen.getByLabelText("Setup key")).toBeTruthy();
    fireEvent.click(
      screen.getByRole("button", { name: "Where do I find it?" }),
    );
    expect(
      dialog.contains(
        await screen.findByRole("dialog", {
          name: "Where to find the setup key",
        }),
      ),
    ).toBe(true);
  });

  it("editing a credential without 2FA opens on the default method", async () => {
    renderEditPasswordCredentialsModal(
      editingPasswordCredential,
      undefined,
      undefined,
      "authenticator",
    );
    expect(await screen.findByLabelText("Setup key")).toBeTruthy();
    expect(screen.queryByText("Paste the setup key to save.")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(
      await screen.findByText("Paste the setup key to save."),
    ).toBeTruthy();
  });

  it("opens 2FA on the email method for a magic-link prompt", async () => {
    renderRecordingModal({
      defaultTotpType: "email",
      heading: "Add Magic Link",
    });

    expect(
      await screen.findByRole("heading", { name: "Add Magic Link" }),
    ).toBeTruthy();
    expect(
      screen.getByRole("combobox", { name: "Two Factor Authentication" })
        .textContent,
    ).toContain("Email");
  });

  it("renders the secret form for a secret override", async () => {
    const view = renderRecordingModal({
      overrideType: CredentialModalTypes.SECRET,
      heading: "Add Secret",
    });

    expect(
      await screen.findByRole("heading", { name: "Add Secret" }),
    ).toBeTruthy();
    expect(screen.getByLabelText("Label (optional)")).toBeTruthy();
    expect(screen.getByLabelText("Secret").getAttribute("type")).toBe(
      "password",
    );
    expect(screen.getByLabelText("Name for this secret")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Add secret" })).toBeTruthy();
    expect(screen.queryByLabelText("Stay signed in between runs")).toBeNull();
    view.unmount();
    renderRecordingModal({
      overrideType: CredentialModalTypes.SECRET,
      editingCredential: {
        ...editingPasswordCredential,
        credential_type: "secret",
        credential: { secret_label: "API key" },
      },
    });
    const label = screen.getByLabelText("Label (optional)");
    const secret = screen.getByLabelText("Secret") as HTMLInputElement;
    expect(secret.autocomplete).toBe("new-password");
    expect(secret.placeholder).toMatch(/^•+$/);
    fireEvent.change(label, { target: { value: "Key" } });
    expect(secret.placeholder).toBe("Type the secret again");
    fireEvent.change(label, { target: { value: "API key" } });
    expect(secret.placeholder).toMatch(/^•+$/);
  });
});

describe("CredentialsModal folder selection", () => {
  const LOGIN_URL = "https://example.com/login";
  const folders = ["Team folder", "Other folder"].map((title, index) => ({
    folder_id: `folder-${index + 1}`,
    organization_id: "org_1",
    title,
    description: null,
    credential_count: 0,
    created_at: "2026-10-18T00:00:00Z",
    modified_at: "2026-10-18T00:00:00Z",
  }));
  // Everything the form did, in order: requests, then what its host was told.
  let events: string[];
  let created: CreateCredentialRequest[];
  let patched: object[];
  let toasts: { title?: string; description?: string }[];

  beforeEach(() => {
    installEmailCredentialHooks();
    events = [];
    created = [];
    patched = [];
    toasts = [];
    toastMock.mockImplementation((toast) => toasts.push(toast));
    getMock.mockImplementation(async (path: string) => ({
      data: path === "/credential_folders" ? folders : [],
    }));
    patchMock.mockImplementation(async (path: string, body: object) => {
      events.push(`PATCH ${path}`);
      patched.push(body);
      return { data: {} };
    });
    deleteMock.mockImplementation(async (path: string) => {
      events.push(`DELETE ${path}`);
      return { data: {} };
    });
  });
  afterEach(() => {
    for (const mock of [toastMock, postMock, patchMock, deleteMock])
      mock.mockReset();
  });

  function answerCreates(
    ...answers: Array<
      { credential_id: string; folder_id: string | null } | AxiosError
    >
  ) {
    postMock.mockImplementation(
      async (path: string, body: CreateCredentialRequest) => {
        events.push(`POST ${path}`);
        created.push(body);
        const answer = answers.shift();
        if (answer instanceof AxiosError) throw answer;
        return { data: { name: "Portal", ...answer } };
      },
    );
  }

  function renderForm() {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <PageSlotsProvider value={{ permissions: adminPermissions }}>
          <MemoryRouter>
            <CredentialsModal
              isOpen
              onOpenChange={(open) => events.push(`open ${open}`)}
              overrideType={CredentialModalTypes.PASSWORD}
              defaultTestUrl={LOGIN_URL}
              allowFolderSelection
              onCredentialCreated={(id, name) =>
                events.push(`created ${id} ${name}`)
              }
            />
          </MemoryRouter>
        </PageSlotsProvider>
      </QueryClientProvider>,
    );
    fireEvent.change(screen.getByLabelText("Name for this login"), {
      target: { value: "Portal" },
    });
    fireEvent.change(screen.getByLabelText("Username or email"), {
      target: { value: "user@example.com" },
    });
    fireEvent.change(document.querySelector('input[type="password"]')!, {
      target: { value: "pw-1" },
    });
  }

  const folderButton = () => screen.findByRole("button", { name: /^Folder/ });
  async function pickFolder(title: string) {
    fireEvent.click(await folderButton());
    fireEvent.click(await screen.findByRole("button", { name: title }));
    await waitFor(async () =>
      expect((await folderButton()).textContent).toContain(title),
    );
  }
  async function save() {
    const button = screen.getByRole("button", { name: "Add login" });
    await waitFor(() => expect(button).toHaveProperty("disabled", false));
    fireEvent.click(button);
  }

  // Bug: the chat resumes before the user has seen where the login was saved.
  it("selected folder: sends its id, confirms the saved folder, and reports the login on Continue", async () => {
    answerCreates({ credential_id: "cred-1", folder_id: "folder-1" });
    renderForm();
    await pickFolder("Team folder");
    await save();

    await screen.findByText(/Portal.*Team folder/);
    expect(created).toMatchObject([{ folder_id: "folder-1" }]);
    expect(patched).toMatchObject([{ tested_url: LOGIN_URL }]);
    expect(patched[0]).not.toHaveProperty("folder_id");
    expect(events).toEqual(["POST /credentials", "PATCH /credentials/cred-1"]);

    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    expect(events.slice(2)).toEqual(["created cred-1 Portal", "open false"]);
  }, 10_000);

  // Bug: Escape on the confirmation drops the saved login, or also stops the page's own work.
  it("Escape on the confirmation counts as Continue and stays in the form", async () => {
    const recordKey = (event: KeyboardEvent) =>
      events.push(`page saw ${event.key}`);
    window.addEventListener("keydown", recordKey);
    try {
      answerCreates({ credential_id: "cred-1", folder_id: "folder-1" });
      renderForm();
      await pickFolder("Team folder");
      await save();
      fireEvent.keyDown(
        await screen.findByRole("button", { name: "Continue" }),
        { key: "Escape" },
      );
      expect(events.slice(2)).toEqual(["created cred-1 Portal", "open false"]);
    } finally {
      window.removeEventListener("keydown", recordKey);
    }
  }, 10_000);

  // Bug: a refused folder closes the form or resumes the chat without a login.
  it("rejected folder: keeps the form and its values, and saves in another folder", async () => {
    answerCreates(axiosErrorWithDetail("Credential folder not found", 404), {
      credential_id: "cred-2",
      folder_id: "folder-2",
    });
    renderForm();
    await pickFolder("Team folder");
    await save();
    await waitFor(() =>
      expect(toasts).toMatchObject([
        {
          title: expect.stringContaining("Team folder"),
          description: "Credential folder not found",
        },
      ]),
    );
    expect(events).toEqual(["POST /credentials"]);

    await pickFolder("Other folder");
    await save();
    await screen.findByText(/Portal.*Other folder/);
    expect(created[1]).toMatchObject({
      folder_id: "folder-2",
      credential: { username: "user@example.com", password: "pw-1" },
    });
  }, 10_000);

  // Bug: a login saved without a folder needs an extra click, sends a folder key, or loses its login page.
  it("omitted folder: sends no folder and finishes at once", async () => {
    answerCreates({ credential_id: "cred-1", folder_id: null });
    renderForm();
    expect((await folderButton()).textContent).toContain("No folder");
    await save();
    await waitFor(() =>
      expect(events).toEqual([
        "POST /credentials",
        "PATCH /credentials/cred-1",
        "created cred-1 Portal",
        "open false",
      ]),
    );
    expect(created[0]).not.toHaveProperty("folder_id");
    expect(patched).toMatchObject([{ tested_url: LOGIN_URL }]);
  }, 10_000);

  // Bug: a login filed elsewhere resumes the chat, or a retry leaves two logins.
  it.each(["folder-2", null])(
    "removes a login the server put in %s and leaves the form open",
    async (returnedFolder) => {
      answerCreates(
        { credential_id: "cred-1", folder_id: returnedFolder },
        { credential_id: "cred-2", folder_id: "folder-1" },
      );
      renderForm();
      await pickFolder("Team folder");
      await save();
      await waitFor(() =>
        expect(toasts).toMatchObject([
          { title: expect.stringContaining("Team folder") },
        ]),
      );
      await save();
      await screen.findByRole("button", { name: "Continue" });
      expect(events).toEqual([
        "POST /credentials",
        "DELETE /credentials/cred-1",
        "POST /credentials",
        "PATCH /credentials/cred-2",
      ]);
    },
    10_000,
  );
});
