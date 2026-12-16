// @vitest-environment jsdom

import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import CloudContext from "@/store/CloudContext";
import { CredentialAuthenticatorSupportProvider } from "./CredentialAuthenticatorSupportContext";
import {
  PasswordCredentialContent,
  type PasswordCredentialContentValues as Values,
} from "./PasswordCredentialContent";
import { CredentialsModal } from "./CredentialsModal";
import {
  LoginFields,
  chooseMethod,
  openMenu,
  sampleAuthenticatorApp,
} from "@/routes/credentials/credentialWindow/menuTestUtils";
import { CredentialModalTypes } from "./useCredentialModalState";

const mockEmailCredentials = vi.hoisted(() => ({
  google: vi.fn(),
  microsoft: vi.fn(),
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

const mockRegisteredNumbers = vi.hoisted(() =>
  vi.fn(
    (): {
      phone_number_id: string;
      phone_number: string;
      status: string;
    }[] => [],
  ),
);
const forwardingAvailability = vi.hoisted(() => ({ available: false }));

vi.mock("@/hooks/useTwilioIntegration", () => ({
  useTwilioCredentialQuery: () => ({
    data: { available: false, credential: null },
    isLoading: false,
    isError: false,
  }),
  useTwilioPhoneNumbersQuery: () => ({
    data: [],
    isLoading: false,
    isError: false,
  }),
  useRegisteredPhoneNumbersQuery: () => ({
    data: mockRegisteredNumbers(),
    isLoading: false,
    isError: false,
  }),
}));

vi.mock("@/hooks/useCredentialGetter", () => ({
  useCredentialGetter: () => null,
}));
vi.mock("@/hooks/useCustomCredentialServiceConfig", () => ({
  useCustomCredentialServiceConfig: () => ({ parsedConfig: null }),
}));
vi.mock("@/routes/workflows/hooks/useCredentialsQuery", () => ({
  useCredentialsQuery: () => ({ data: [] }),
}));
vi.mock("@/hooks/useFeatureFlag", () => ({
  useFeatureFlag: () => false,
}));
vi.mock("@/hooks/useEmailForwarding", () => ({
  useForwardingCapability: () => forwardingAvailability.available,
}));
vi.mock("@/components/emailForwarding/CredentialForwardingAddress", () => ({
  CredentialForwardingAddress: () => <div>Forwarding address controls</div>,
}));

const INITIAL_VALUES: Values = {
  username: "",
  password: "",
  totp: "",
  totp_type: "none",
  totp_identifier: "",
};

const SAVED_VALUES: Values = {
  username: "user@example.com",
  password: "",
  totp: "",
  totp_type: "email",
  totp_identifier: "saved-totp-id@example.com",
};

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

describe("PasswordCredentialContent — saved authenticator precedence", () => {
  it("shows saved authenticator precedence in the modal for a text credential", async () => {
    installEmailCredentialHooks();
    render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter>
          <CredentialsModal
            isOpen
            onOpenChange={vi.fn()}
            overrideType={CredentialModalTypes.PASSWORD}
            editingCredential={{
              credential_id: "cred_text",
              credential_type: "password",
              name: "Text login",
              credential: {
                username: "user@example.com",
                totp_type: "text",
                totp_identifier: "+15551234567",
                has_totp: true,
              },
            }}
          />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(await screen.findByText(/This login has a setup key/)).toBeTruthy();
  });

  it.each(["text", "email"])(
    "shows saved authenticator precedence on the %s tab",
    (totp_type) => {
      installEmailCredentialHooks();
      const fields = (
        <MemoryRouter>
          <PasswordCredentialContent
            values={{ ...INITIAL_VALUES, totp_type }}
            hasTotp
            onChange={vi.fn()}
            editMode
          />
        </MemoryRouter>
      );

      const { rerender } = render(
        <CloudContext.Provider value={false}>{fields}</CloudContext.Provider>,
      );
      expect(screen.queryByRole("link", { name: "Contact us" })).toBeNull();
      rerender(<CloudContext.Provider value>{fields}</CloudContext.Provider>);
      expect(
        screen.getByRole("link", { name: "Contact us" }).getAttribute("href"),
      ).toBe("https://www.skyvern.com/contact");
      expect(
        screen.getByRole("link", { name: "How codes reach Skyvern" }),
      ).toBeTruthy();
      expect(screen.getByText(/This login has a setup key/)).toBeTruthy();
    },
  );

  it.each([
    { hasTotp: true, totp: "" },
    { hasTotp: true, totp: "JBSWY3DPEHPK3PXP" },
    { hasTotp: false, totp: "" },
    { hasTotp: false, totp: "JBSWY3DPEHPK3PXP" },
  ])("uses has_totp=$hasTotp when totp='$totp'", ({ hasTotp, totp }) => {
    render(
      <MemoryRouter>
        <PasswordCredentialContent
          values={{ ...INITIAL_VALUES, totp_type: "authenticator", totp }}
          hasTotp={hasTotp}
          onChange={vi.fn()}
          editMode
        />
      </MemoryRouter>,
    );

    expect(screen.getByText("Setup key")).toBeTruthy();
    expect((screen.getByLabelText("Setup key") as HTMLInputElement).value).toBe(
      totp,
    );
    expect(screen.queryByText(/This login has a setup key/)).toBeNull();
  });
});

describe("PasswordCredentialContent — additional two-factor methods", () => {
  const additionalMethod = {
    value: "security_device",
    requestType: "none" as const,
    label: "Security Device",
    initialState: { deviceCode: "" },
    renderFields: ({
      state,
      setState,
      configured,
    }: {
      state: Record<string, string | number | boolean>;
      setState: (next: Record<string, string | number | boolean>) => void;
      configured: boolean;
    }) => (
      <>
        <label>
          Device code
          <input
            value={String(state.deviceCode ?? "")}
            onChange={(event) =>
              setState({ ...state, deviceCode: event.target.value })
            }
          />
        </label>
        <span>{configured ? "Configured" : "Not configured"}</span>
      </>
    ),
    validate: () => null,
    onSaved: vi.fn(),
  };

  it("renders methods supplied by the context as additional options", () => {
    render(
      <CredentialAuthenticatorSupportProvider
        value={{ additionalTwoFactorMethods: [additionalMethod] }}
      >
        <MemoryRouter>
          <LoginFields
            values={INITIAL_VALUES}
            onChange={vi.fn()}
            additionalTwoFactorStates={{
              security_device: additionalMethod.initialState,
            }}
            onAdditionalTwoFactorStateChange={vi.fn()}
          />
        </MemoryRouter>
      </CredentialAuthenticatorSupportProvider>,
    );

    chooseMethod("Security Device");

    expect(screen.getByLabelText("Device code")).toBeTruthy();
    expect(screen.getByText("Not configured")).toBeTruthy();
  });

  it("marks a response-matched method as configured in edit mode", () => {
    render(
      <CredentialAuthenticatorSupportProvider
        value={{ additionalTwoFactorMethods: [additionalMethod] }}
      >
        <MemoryRouter>
          <PasswordCredentialContent
            values={{ ...INITIAL_VALUES, totp_type: "security_device" }}
            onChange={vi.fn()}
            editMode
            savedTotpType="security_device"
            additionalTwoFactorStates={{
              security_device: additionalMethod.initialState,
            }}
            onAdditionalTwoFactorStateChange={vi.fn()}
          />
        </MemoryRouter>
      </CredentialAuthenticatorSupportProvider>,
    );

    expect(screen.getByText("Security Device")).toBeTruthy();
    expect(screen.getByText("Configured")).toBeTruthy();
  });

  it("does not render an additional option with the default context", () => {
    render(
      <MemoryRouter>
        <PasswordCredentialContent
          values={INITIAL_VALUES}
          onChange={vi.fn()}
          additionalTwoFactorStates={{}}
          onAdditionalTwoFactorStateChange={vi.fn()}
        />
      </MemoryRouter>,
    );

    expect(openMenu().queryByText("Security Device")).toBeNull();
  });
});

describe("PasswordCredentialContent — built-in two-factor methods", () => {
  beforeEach(() => {
    installEmailCredentialHooks();
  });

  it("keeps 2FA optional and allows the selected method to be deselected", async () => {
    const onChange = vi.fn();
    render(
      <MemoryRouter>
        <LoginFields values={INITIAL_VALUES} onChange={onChange} />
      </MemoryRouter>,
    );

    const menu = openMenu();
    expect(onChange).not.toHaveBeenCalled();
    const options = menu.getAllByRole("option");
    expect(options).toHaveLength(4);
    ["Off", "Authenticator app", "Email", "Text message"].forEach(
      (name, index) => {
        expect(menu.getByRole("option", { name })).toBe(options[index]);
      },
    );
    fireEvent.keyDown(menu.getByRole("option", { name: "Email" }), {
      key: "Enter",
    });
    expect(
      screen.getByRole("combobox", { name: "Two Factor Authentication" })
        .textContent,
    ).toContain("Email");
    onChange.mockClear();
    const reopened = openMenu();
    expect(onChange).not.toHaveBeenCalled();
    await waitFor(() =>
      expect(
        reopened
          .getByRole("option", { name: "Email" })
          .getAttribute("aria-selected"),
      ).toBe("true"),
    );
    fireEvent.keyDown(reopened.getByRole("option", { name: "Off" }), {
      key: "Enter",
    });
    expect(onChange).toHaveBeenLastCalledWith(
      expect.objectContaining({ totp_type: "none" }),
    );
  });
});

describe("PasswordCredentialContent email forwarding availability", () => {
  beforeEach(() => {
    installEmailCredentialHooks();
  });

  afterEach(() => {
    forwardingAvailability.available = false;
  });

  it.each([
    ["unavailable", false],
    ["available", true],
  ] as const)(
    "shows the credential forwarding surface only when %s",
    (_, available) => {
      forwardingAvailability.available = available;
      render(
        <MemoryRouter>
          <PasswordCredentialContent
            credentialId="cred_test"
            values={SAVED_VALUES}
            onChange={vi.fn()}
          />
        </MemoryRouter>,
      );

      expect(screen.queryByText("Forwarding address controls") !== null).toBe(
        available,
      );
    },
  );
});

// Mirrors CredentialsModal: starts the form at INITIAL_VALUES, then after mount
// applies the loaded credential via setPasswordCredentialValues — same flow
// that produced SKY-9864.
function ModalLikeHarness({
  appliedValues,
  onChangeSpy,
}: {
  appliedValues: Values | null;
  onChangeSpy: (next: Values) => void;
}) {
  const [values, setValues] = useState<Values>(INITIAL_VALUES);
  useEffect(() => {
    if (appliedValues) {
      setValues(appliedValues);
    }
  }, [appliedValues]);
  return (
    <MemoryRouter>
      <PasswordCredentialContent
        values={values}
        onChange={(next) => {
          onChangeSpy(next);
          setValues(next);
        }}
        editMode
      />
    </MemoryRouter>
  );
}

describe("PasswordCredentialContent — edit-mode hydration (SKY-9864 regression)", () => {
  beforeEach(() => {
    installEmailCredentialHooks();
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("preserves saved totp_identifier when modal hydrates an email-TOTP credential into a form that started at PASSWORD_CREDENTIAL_INITIAL_VALUES", async () => {
    const onChangeSpy = vi.fn();

    const { rerender } = render(
      <ModalLikeHarness appliedValues={null} onChangeSpy={onChangeSpy} />,
    );

    // Now simulate the modal applying the loaded credential's values via
    // setPasswordCredentialValues (a single render with a non-null appliedValues
    // prop, then the inner useEffect calls setValues).
    await act(async () => {
      rerender(
        <ModalLikeHarness
          appliedValues={SAVED_VALUES}
          onChangeSpy={onChangeSpy}
        />,
      );
    });

    // The component must NOT have called onChange with totp_identifier set to
    // the username — that would silently corrupt the saved value on next save.
    const corruptingCalls = onChangeSpy.mock.calls.filter((call) => {
      const next = call[0] as Values;
      return (
        next.totp_identifier === SAVED_VALUES.username &&
        next.totp_identifier !== SAVED_VALUES.totp_identifier
      );
    });
    expect(corruptingCalls).toEqual([]);
  });

  it("auto-fills totp_identifier with the username when the user explicitly switches the method to Email and the identifier is blank", async () => {
    const onChangeSpy = vi.fn();

    render(
      <ModalLikeHarness
        appliedValues={{
          username: "new-user@example.com",
          password: "",
          totp: "",
          totp_type: "none",
          totp_identifier: "",
        }}
        onChangeSpy={onChangeSpy}
      />,
    );

    chooseMethod("Email");

    const autoFillCall = onChangeSpy.mock.calls.find((call) => {
      const next = call[0] as Values;
      return (
        next.totp_type === "email" &&
        next.totp_identifier === "new-user@example.com"
      );
    });
    expect(autoFillCall).toBeTruthy();
  });

  it("renders the connected account picker for Email and preserves manual entry", async () => {
    const onChangeSpy = vi.fn();

    render(
      <ModalLikeHarness
        appliedValues={{
          username: "connected@gmail.test",
          password: "",
          totp: "",
          totp_type: "email",
          totp_identifier: "connected@gmail.test",
        }}
        onChangeSpy={onChangeSpy}
      />,
    );

    expect(
      await screen.findByRole("combobox", {
        name: "Connected email account",
      }),
    ).toBeTruthy();
    const modeToggle = screen.getByRole("button", { name: "Enter manually" });
    fireEvent.click(modeToggle);
    const identifierInput = modeToggle
      .closest(".min-w-0")
      ?.querySelector("input");
    expect(identifierInput).toBeTruthy();
    fireEvent.change(identifierInput as HTMLInputElement, {
      target: { value: "manual@example.test" },
    });

    expect(onChangeSpy).toHaveBeenCalledWith(
      expect.objectContaining({
        totp_type: "email",
        totp_identifier: "manual@example.test",
      }),
    );
  });

  it("switches from the SMS picker to manual entry without duplicate controls", async () => {
    mockRegisteredNumbers.mockReturnValue([
      {
        phone_number_id: "phone_1",
        phone_number: "+15551234567",
        status: "active",
      },
    ]);
    const onChangeSpy = vi.fn();
    try {
      render(
        <ModalLikeHarness
          appliedValues={{
            ...SAVED_VALUES,
            totp_type: "text",
            totp_identifier: "+15551234567",
          }}
          onChangeSpy={onChangeSpy}
        />,
      );
      const field = await screen.findByRole("group", {
        name: "Phone number that gets the codes",
      });
      expect(within(field).getByRole("combobox")).toBeTruthy();
      expect(field.querySelector("input")).toBeNull();
      fireEvent.click(
        screen.getByRole("button", { name: "Enter number manually" }),
      );
      expect(within(field).queryByRole("combobox")).toBeNull();
      const input = field.querySelector("input");
      expect(input).toBeTruthy();
      fireEvent.change(input!, { target: { value: "+15557654321" } });
      expect(onChangeSpy).toHaveBeenLastCalledWith(
        expect.objectContaining({
          totp_type: "text",
          totp_identifier: "+15557654321",
        }),
      );
      fireEvent.click(
        screen.getByRole("button", { name: "Choose a connected number" }),
      );
      expect(within(field).getByRole("combobox")).toBeTruthy();
      expect(field.querySelector("input")).toBeNull();
    } finally {
      mockRegisteredNumbers.mockReturnValue([]);
    }
  });

  it("lets users enter a setup key after choosing Authenticator app", async () => {
    const onChangeSpy = vi.fn();

    render(
      <MemoryRouter>
        <LoginFields
          values={{
            username: "user@example.com",
            password: "",
            totp: "",
            totp_type: "none",
            totp_identifier: "",
          }}
          onChange={onChangeSpy}
          editMode
        />
      </MemoryRouter>,
    );

    chooseMethod("Authenticator app");

    const authenticatorKeyInput = screen.getByPlaceholderText(
      "Paste the key or a QR code",
    );
    expect(
      screen.getByRole("button", { name: "Choose a picture of the QR code" }),
    ).toBeTruthy();

    fireEvent.change(authenticatorKeyInput, {
      target: { value: "JBSWY3DPEHPK3PXP" },
    });

    expect(onChangeSpy).toHaveBeenCalledWith(
      expect.objectContaining({
        totp: "JBSWY3DPEHPK3PXP",
        totp_type: "authenticator",
      }),
    );
  });

  it("masks the saved setup key and focuses the empty field on replacement", () => {
    render(
      <MemoryRouter>
        <PasswordCredentialContent
          values={{
            username: "user@example.com",
            password: "",
            totp: "",
            totp_type: "authenticator",
            totp_identifier: "",
          }}
          onChange={vi.fn()}
          editMode
          savedTotpType="authenticator"
        />
      </MemoryRouter>,
    );

    const key = screen.getByLabelText("Setup key") as HTMLInputElement;
    expect(key.readOnly).toBe(true);
    expect(key.value).toBe("");
    expect(key.placeholder).toMatch(/^•+$/);
    expect(key.previousElementSibling?.tagName).toBe("svg");
    expect(
      screen.queryByRole("button", { name: "Toggle setup key visibility" }),
    ).toBeNull();
    const upload = screen.getByLabelText("Upload QR code image");
    let opened = false;
    upload.addEventListener("click", () => {
      opened = true;
    });
    fireEvent.click(
      screen.getByRole("button", { name: "Choose a picture of the QR code" }),
    );
    expect(opened).toBe(true);
    fireEvent.click(
      within(key.closest<HTMLElement>(".cw-cell")!).getByRole("button", {
        name: "Replace",
      }),
    );
    expect(key.readOnly).toBe(false);
    expect(key.placeholder).toBe("Paste the key or a QR code");
    expect(key.previousElementSibling).toBeNull();
    expect(document.activeElement).toBe(key);
  });

  it("does not select a 2FA method when a new credential opens the section", async () => {
    const onChangeSpy = vi.fn();

    render(
      <MemoryRouter>
        <PasswordCredentialContent
          values={{
            username: "new-user@example.com",
            password: "password",
            totp: "",
            totp_type: "none",
            totp_identifier: "",
          }}
          onChange={onChangeSpy}
        />
      </MemoryRouter>,
    );

    const menu = openMenu();
    expect(onChangeSpy).not.toHaveBeenCalled();
    await waitFor(() =>
      expect(
        menu.getByRole("option", { name: "Off" }).getAttribute("aria-selected"),
      ).toBe("true"),
    );
  });

  it("keeps Authenticator App selected when the user types a key", async () => {
    const onChangeSpy = vi.fn();

    render(
      <MemoryRouter>
        <LoginFields
          values={{
            username: "new-user@example.com",
            password: "password",
            totp: "",
            totp_type: "none",
            totp_identifier: "",
          }}
          onChange={onChangeSpy}
        />
      </MemoryRouter>,
    );

    chooseMethod("Authenticator app");
    fireEvent.change(
      screen.getByPlaceholderText("Paste the key or a QR code"),
      {
        target: { value: "JBSWY3DPEHPK3PXP" },
      },
    );

    const typedCall = onChangeSpy.mock.calls.find((call) => {
      const next = call[0] as Values;
      return (
        next.totp_type === "authenticator" && next.totp === "JBSWY3DPEHPK3PXP"
      );
    });
    expect(typedCall).toBeTruthy();
    const key = screen.getByLabelText("Setup key") as HTMLInputElement;
    expect(key.type).toBe("password");
    expect(key.readOnly).toBe(false);
    const field = within(key.closest<HTMLElement>(".cw-cell")!);
    const eye = field.getByRole("button", {
      name: "Toggle setup key visibility",
    });
    expect(
      field.getByRole("button", { name: "Choose a picture of the QR code" }),
    ).toBeTruthy();
    fireEvent.click(eye);
    expect(key.type).toBe("text");
    expect(key.value).toBe("JBSWY3DPEHPK3PXP");
    fireEvent.click(eye);
    for (const value of [
      "otpauth:",
      "otpauth://totp/ops@example.com?secret=abc",
    ]) {
      fireEvent.change(key, { target: { value } });
      expect(key.value).toBe(value);
      expect(key.readOnly).toBe(false);
      expect(key.type).toBe("password");
    }
    fireEvent.click(eye);
    fireEvent.click(field.getByRole("button", { name: "Replace" }));
    expect(key.value).toBe("");
    expect(document.activeElement).toBe(key);
    fireEvent.change(key, { target: { value: "another-key" } });
    expect(key.type).toBe("password");
  });

  it("imports an otpauth URI from an uploaded QR code image", async () => {
    const onChangeSpy = vi.fn();
    const imageBitmap = { close: vi.fn() } as unknown as ImageBitmap;
    class MockBarcodeDetector {
      detect = vi.fn().mockResolvedValue([
        {
          rawValue:
            "otpauth://totp/user@example.com?secret=JBSWY3DPEHPK3PXP&issuer=Example",
        },
      ]);
    }
    vi.stubGlobal("createImageBitmap", vi.fn().mockResolvedValue(imageBitmap));
    vi.stubGlobal("BarcodeDetector", MockBarcodeDetector);

    const fields = (
      <MemoryRouter>
        <LoginFields
          values={{
            username: "new-user@example.com",
            password: "password",
            totp: "",
            totp_type: "none",
            totp_identifier: "",
          }}
          onChange={onChangeSpy}
        />
      </MemoryRouter>
    );
    const { rerender } = render(
      <CredentialAuthenticatorSupportProvider value={{}}>
        {fields}
      </CredentialAuthenticatorSupportProvider>,
    );

    chooseMethod("Authenticator app");
    fireEvent.change(screen.getByLabelText("Upload QR code image"), {
      target: {
        files: [new File(["qr"], "totp.png", { type: "image/png" })],
      },
    });

    await waitFor(() => {
      const qrCall = onChangeSpy.mock.calls.find((call) => {
        const next = call[0] as Values;
        return (
          next.totp_type === "authenticator" &&
          next.totp.startsWith("otpauth://totp/")
        );
      });
      expect(qrCall).toBeTruthy();
    });
    expect(imageBitmap.close).toHaveBeenCalled();
    const key = screen.getByLabelText("Setup key") as HTMLInputElement;
    expect(key.value).toBe("Key read from QR code");
    expect(key.readOnly).toBe(true);
    expect(
      screen.getByRole("button", { name: "Choose a picture of the QR code" }),
    ).toBeTruthy();
    expect(
      screen.queryByRole("button", { name: "Toggle setup key visibility" }),
    ).toBeNull();
    const paste = (value: string) =>
      fireEvent.paste(key, { clipboardData: { getData: () => value } });
    paste(
      encodeURIComponent(
        "otpauth://totp/Vendor%20portal%3Aops@example.com?secret=abc",
      ),
    );
    expect(key.value).toBe("Key read from QR code");
    paste("otpauth://totp/ops@example.com?secret=abc");
    expect(key.value).toBe("Key read from QR code");
    paste("otpauth://totp/ops@example.com?secret=ab-c%2027==");
    expect(key.value).toBe("Key read from QR code");
    for (const uri of [
      "https://portal.example.com/?secret=abc",
      "otpauth-migration://offline?data=abc",
      "otpauth://hotp/ops@example.com?secret=abc",
      "otpauth://totp/ops@example.com?issuer=Sample",
      "otpauth://totp/ops@example.com?secret=%20",
      "otpauth://totp/ops@example.com?secret=!!!",
      "otpauth://totp/ops@example.com?secret=ab8",
      "otpauth://totp/ops@example.com?secret=a=b",
      "otpauth://totp/ops@example.com?othersecret=abc",
      "unknown://activate?issuer=Sample&secret=abc",
      "otpauth://totp/broken%xx?secret=abc",
      "https://[broken",
      encodeURIComponent("otpauth://hotp/ops@example.com?secret=abc"),
    ]) {
      paste(uri);
      expect(key.value).toBe("Can't read this QR code");
      expect(key.readOnly).toBe(true);
      expect(key.classList.contains("cw-error")).toBe(true);
      expect(screen.queryByRole("img")).toBeNull();
      expect(
        screen.getByText(
          "Get the setup key from the website’s security settings.",
        ),
      ).toBeTruthy();
    }

    paste("sampleauth://activate?sample-key=abc");
    expect(key.value).toBe("Can't read this QR code");
    expect(
      screen.getByText(
        "Get the setup key from the website’s security settings.",
      ),
    ).toBeTruthy();
    const authenticatorApps = [sampleAuthenticatorApp];
    rerender(
      <CredentialAuthenticatorSupportProvider value={{ authenticatorApps }}>
        {fields}
      </CredentialAuthenticatorSupportProvider>,
    );
    expect(key.value).toBe("Needs the Enterprise plan");
    expect(key.classList.contains("cw-error")).toBe(true);
    expect(screen.getByAltText("Sample")).toBeTruthy();
    expect(
      screen.getByText("On the Sample setup page, pick “Use a code”."),
    ).toBeTruthy();

    rerender(
      <CredentialAuthenticatorSupportProvider
        value={{ authenticatorApps, readsAppCodes: true }}
      >
        {fields}
      </CredentialAuthenticatorSupportProvider>,
    );
    expect(key.value).toBe("Key read from QR code");
    expect(key.classList.contains("cw-error")).toBe(false);
    expect(screen.getByAltText("Sample")).toBeTruthy();
    expect(screen.queryByText(/On the Sample setup page/)).toBeNull();
    paste("otpauth://totp/ops@example.com?issuer=Sample&secret=abc");
    expect(key.value).toBe("Key read from QR code");
    expect(screen.queryByAltText("Sample")).toBeNull();
    paste("sampleauth://activate?otherkey=abc");
    expect(key.value).toBe("No key in this QR code");
    expect(screen.getByAltText("Sample")).toBeTruthy();
    paste("plain-key");
    expect(
      screen.getByRole("button", { name: "Toggle setup key visibility" }),
    ).toBeTruthy();
    expect(key.type).toBe("password");
    expect(key.readOnly).toBe(false);
  });

  it("imports a non-otpauth QR payload for server-side validation", async () => {
    const onChangeSpy = vi.fn();
    const imageBitmap = { close: vi.fn() } as unknown as ImageBitmap;
    class MockBarcodeDetector {
      detect = vi.fn().mockResolvedValue([
        {
          rawValue: "custom-authenticator://activate?payload=opaque",
        },
      ]);
    }
    vi.stubGlobal("createImageBitmap", vi.fn().mockResolvedValue(imageBitmap));
    vi.stubGlobal("BarcodeDetector", MockBarcodeDetector);

    render(
      <MemoryRouter>
        <LoginFields
          values={{
            username: "new-user@example.com",
            password: "password",
            totp: "",
            totp_type: "none",
            totp_identifier: "",
          }}
          onChange={onChangeSpy}
        />
      </MemoryRouter>,
    );

    chooseMethod("Authenticator app");
    fireEvent.change(screen.getByLabelText("Upload QR code image"), {
      target: {
        files: [new File(["qr"], "totp.png", { type: "image/png" })],
      },
    });

    await waitFor(() => {
      const qrCall = onChangeSpy.mock.calls.find((call) => {
        const next = call[0] as Values;
        return (
          next.totp_type === "authenticator" &&
          next.totp === "custom-authenticator://activate?payload=opaque"
        );
      });
      expect(qrCall).toBeTruthy();
    });
    expect(imageBitmap.close).toHaveBeenCalled();
  });

  it("shows an inline fallback when the browser cannot scan QR codes", async () => {
    const onChangeSpy = vi.fn();
    vi.stubGlobal("BarcodeDetector", undefined);

    render(
      <MemoryRouter>
        <LoginFields
          values={{
            username: "new-user@example.com",
            password: "password",
            totp: "",
            totp_type: "none",
            totp_identifier: "",
          }}
          onChange={onChangeSpy}
        />
      </MemoryRouter>,
    );

    chooseMethod("Authenticator app");
    fireEvent.change(screen.getByLabelText("Upload QR code image"), {
      target: {
        files: [new File(["qr"], "totp.png", { type: "image/png" })],
      },
    });

    await waitFor(() => {
      expect(
        screen.getByText(
          "QR scanning is not supported by this browser. Paste the setup key or otpauth:// URI instead.",
        ),
      ).toBeTruthy();
    });
  });

  it("shows the QR fallback when the browser rejects QR detection", async () => {
    const onChangeSpy = vi.fn();
    const createImageBitmapMock = vi.fn();
    class MockBarcodeDetector {
      constructor() {
        throw new TypeError("Unsupported barcode format");
      }

      detect = vi.fn();
    }
    vi.stubGlobal("createImageBitmap", createImageBitmapMock);
    vi.stubGlobal("BarcodeDetector", MockBarcodeDetector);

    render(
      <MemoryRouter>
        <LoginFields
          values={{
            username: "new-user@example.com",
            password: "password",
            totp: "",
            totp_type: "none",
            totp_identifier: "",
          }}
          onChange={onChangeSpy}
        />
      </MemoryRouter>,
    );

    chooseMethod("Authenticator app");
    fireEvent.change(screen.getByLabelText("Upload QR code image"), {
      target: {
        files: [new File(["qr"], "totp.png", { type: "image/png" })],
      },
    });

    await waitFor(() => {
      expect(
        screen.getByText(
          "QR scanning is not supported by this browser. Paste the setup key or otpauth:// URI instead.",
        ),
      ).toBeTruthy();
    });
    expect(createImageBitmapMock).not.toHaveBeenCalled();
  });

  it("preserves an intentionally-empty totp_identifier when hydrating a saved email-TOTP credential", async () => {
    // Regression for the empty-string false-positive in the username-rename
    // follow-on path: at mount, prevUsername="" and identifier="". After
    // hydration, identifier is still "" — same value as prevUsername, so
    // identifierMatchedPrevUsername=true. Without the prevUsername!=="" guard,
    // the effect silently fires updateValues({ totp_identifier: username }),
    // overwriting a value the user deliberately saved as blank.
    const onChangeSpy = vi.fn();

    const { rerender } = render(
      <ModalLikeHarness appliedValues={null} onChangeSpy={onChangeSpy} />,
    );

    await act(async () => {
      rerender(
        <ModalLikeHarness
          appliedValues={{
            username: "user@example.com",
            password: "",
            totp: "",
            totp_type: "email",
            totp_identifier: "",
          }}
          onChangeSpy={onChangeSpy}
        />,
      );
    });

    const refillCalls = onChangeSpy.mock.calls.filter((call) => {
      const next = call[0] as Values;
      return next.totp_identifier === "user@example.com";
    });
    expect(refillCalls).toEqual([]);
  });

  it("clears totp_identifier when the user switches the method from Email to Text", async () => {
    // Symmetric to the Text → Email reseed case: an email-shaped identifier
    // (or anything from email mode) isn't a valid phone number, so clicking
    // Text on a saved email-TOTP credential must wipe the field.
    const onChangeSpy = vi.fn();

    render(
      <ModalLikeHarness
        appliedValues={{
          username: "user@example.com",
          password: "",
          totp: "",
          totp_type: "email",
          totp_identifier: "saved-totp-id@example.com",
        }}
        onChangeSpy={onChangeSpy}
      />,
    );

    chooseMethod("Text message");

    const clearCall = onChangeSpy.mock.calls.find((call) => {
      const next = call[0] as Values;
      return next.totp_type === "text" && next.totp_identifier === "";
    });
    expect(clearCall).toBeTruthy();
  });

  it("reseeds totp_identifier to username when the user switches the method from Text to Email", async () => {
    // Regression for the Text→Email case raised in PR review: a phone
    // number entered under Text mode must NOT silently persist as the
    // email identifier when the user clicks the Email tile, since it's
    // not a valid email identifier.
    const onChangeSpy = vi.fn();

    render(
      <ModalLikeHarness
        appliedValues={{
          username: "user@example.com",
          password: "",
          totp: "",
          totp_type: "text",
          totp_identifier: "+14155551234",
        }}
        onChangeSpy={onChangeSpy}
      />,
    );

    chooseMethod("Email");

    const reseedCall = onChangeSpy.mock.calls.find((call) => {
      const next = call[0] as Values;
      return (
        next.totp_type === "email" &&
        next.totp_identifier === "user@example.com"
      );
    });
    expect(reseedCall).toBeTruthy();
  });

  it("decodes uploaded and pasted QR images and leaves text pastes alone", async () => {
    const onChangeSpy = vi.fn();
    const close = vi.fn();
    const detect = vi
      .fn()
      .mockResolvedValue([{ rawValue: "decoded-qr-payload" }]);
    class BarcodeDetector {
      detect: typeof detect;

      constructor() {
        this.detect = detect;
      }
    }
    vi.stubGlobal("BarcodeDetector", BarcodeDetector);
    vi.stubGlobal("createImageBitmap", vi.fn().mockResolvedValue({ close }));

    const { container } = render(
      <MemoryRouter>
        <LoginFields
          values={{
            username: "user@example.com",
            password: "password",
            totp: "",
            totp_type: "authenticator",
            totp_identifier: "",
          }}
          onChange={onChangeSpy}
        />
      </MemoryRouter>,
    );
    const input = container.querySelector('input[type="file"]');
    expect(input).toBeTruthy();
    const file = new File(["qr"], "qr.png", { type: "image/png" });

    await act(async () => {
      fireEvent.change(input as HTMLInputElement, {
        target: { files: [file] },
      });
    });

    await waitFor(() =>
      expect(onChangeSpy).toHaveBeenCalledWith(
        expect.objectContaining({
          totp: "decoded-qr-payload",
          totp_type: "authenticator",
        }),
      ),
    );
    expect(close).toHaveBeenCalled();
    const key = screen.getByLabelText("Setup key") as HTMLInputElement;
    expect(key.value).toBe("decoded-qr-payload");
    expect(
      fireEvent.paste(key, { clipboardData: { files: [], items: [] } }),
    ).toBe(true);
    fireEvent.paste(key, {
      clipboardData: { getData: () => "sampleauth://activate?samplekey=" },
    });
    expect(key.value).toBe("Can't read this QR code");
    expect(screen.queryByAltText("Sample")).toBeNull();
    detect.mockResolvedValueOnce([{ rawValue: "pasted-qr-payload" }]);
    fireEvent.paste(key, { clipboardData: { files: [file] } });
    await waitFor(() => expect(key.value).toBe("pasted-qr-payload"));
  });
});

describe("PasswordCredentialContent — inline authenticator save error", () => {
  afterEach(() => {
    cleanup();
  });

  const AUTH_VALUES: Values = {
    username: "new-user@example.com",
    password: "password",
    totp: "otpauth://totp/user@example.com?secret=BAD",
    totp_type: "authenticator",
    totp_identifier: "",
  };

  it("shows enterprise copy with a contact link for an enterprise-required error", () => {
    render(
      <CredentialAuthenticatorSupportProvider
        value={{ authenticatorApps: [sampleAuthenticatorApp] }}
      >
        <MemoryRouter>
          <PasswordCredentialContent
            values={AUTH_VALUES}
            onChange={vi.fn()}
            authenticatorSaveError={{
              code: "enterprise_required",
              message: "This authenticator requires a Skyvern enterprise plan.",
              vendor: "sample",
            }}
          />
        </MemoryRouter>
      </CredentialAuthenticatorSupportProvider>,
    );

    const enterpriseMessage = screen.getByText(
      "Sample requires a Skyvern enterprise plan.",
    );
    expect(
      screen
        .getByTestId("enterprise-authenticator-upgrade")
        .contains(enterpriseMessage),
    ).toBe(true);
    const contactLink = screen.getByRole("link", { name: "Contact us" });
    expect(contactLink.getAttribute("href")).toBe(
      "https://www.skyvern.com/contact",
    );
    const input = screen.getByLabelText("Setup key");
    expect(input.getAttribute("aria-invalid")).toBe("false");
    expect(screen.queryByRole("alert")).toBeNull();
    expect(input.getAttribute("aria-describedby")).toBeTruthy();
  });

  it("shows actionable no-code-secret copy without a contact link", () => {
    render(
      <MemoryRouter>
        <PasswordCredentialContent
          values={AUTH_VALUES}
          onChange={vi.fn()}
          authenticatorSaveError={{
            code: "no_code_secret",
            message:
              "This QR code only sets up push approvals, and Skyvern can't answer those. Get a setup key from the website instead.",
          }}
        />
      </MemoryRouter>,
    );

    expect(screen.getByText(/push approvals/)).toBeTruthy();
    expect(screen.queryByRole("link", { name: "Contact us" })).toBeNull();
    const input = screen.getByLabelText("Setup key");
    expect(input.getAttribute("aria-invalid")).toBe("true");
    expect(screen.getByRole("alert").textContent).toContain("push approvals");
    const describedBy = input.getAttribute("aria-describedby");
    expect(describedBy).toBeTruthy();
    expect(document.getElementById(describedBy!)?.textContent).toContain(
      "push approvals",
    );
  });

  it("keeps a nameless URI masked after a save failure", () => {
    render(
      <MemoryRouter>
        <LoginFields
          values={{ ...AUTH_VALUES, totp: "" }}
          onChange={vi.fn()}
          authenticatorSaveError={{
            code: "invalid_authenticator_key",
            message: "Invalid setup key.",
          }}
        />
      </MemoryRouter>,
    );

    const input = screen.getByLabelText("Setup key") as HTMLInputElement;
    fireEvent.paste(input, {
      clipboardData: { getData: () => AUTH_VALUES.totp },
    });
    expect(input.value).toBe("Key read from QR code");
    expect(input.readOnly).toBe(true);
    expect(document.body.textContent).not.toContain(AUTH_VALUES.totp);
  });
});
