import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { useState } from "react";
import { PageSlotsProvider } from "@/store/PageSlots";
import { CredentialSourceSelector } from "./CredentialSourceSelector";
import { GoogleOAuthCredentialSelector } from "./GoogleOAuthCredentialSelector";
import { GOOGLE_GMAIL_MODIFY_SCOPE } from "@/util/googleScopes";

const organize = vi.hoisted(() => ({ enabled: true, includeAccounts: false }));

vi.mock("@/hooks/useIntegrationCatalogQuery", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  useIntegrationAppNames: () => [],
}));
vi.mock("@/hooks/useGoogleOAuthCredentials", async (importActual) => ({
  ...(await importActual<typeof import("@/hooks/useGoogleOAuthCredentials")>()),
  useGoogleOAuthCredentials: () => ({
    credentials: [
      {
        id: "goac_synthetic",
        credential_name: "Synthetic account",
        email_address: "SYNTHETIC_EMAIL_LABEL",
        state: "active",
        gmail_organize_available: organize.enabled,
        scopes_granted: ["https://www.googleapis.com/auth/gmail.readonly"],
      },
      ...[false, true].map((read) => ({
        id: read ? "goac_reply" : "goac_send",
        credential_name: read ? "SYNTHETIC_REPLY" : "SYNTHETIC_SEND_ONLY",
        state: "active",
        gmail_organize_available: organize.enabled,
        gmail_send_ready: true,
        scopes_granted: [
          "https://www.googleapis.com/auth/gmail.send",
          ...(read ? ["https://www.googleapis.com/auth/gmail.readonly"] : []),
        ],
      })),
      ...["modify", "full"].map((grant) => ({
        id: `goac_${grant}`,
        credential_name: `SYNTHETIC_${grant.toUpperCase()}`,
        state: "active",
        gmail_organize_available: organize.enabled,
        gmail_send_ready: true,
        scopes_granted: [
          "https://www.googleapis.com/auth/gmail.send",
          grant === "modify"
            ? "https://www.googleapis.com/auth/gmail.modify"
            : "https://mail.google.com/",
        ],
      })),
      ...(organize.includeAccounts
        ? [GOOGLE_GMAIL_MODIFY_SCOPE, "https://mail.google.com/"].map(
            (scope, index) => ({
              id: `goac_organize_${index}`,
              credential_name:
                index === 0 ? "Modify account" : "Full mail account",
              state: "active",
              gmail_organize_available: organize.enabled,
              scopes_granted: [scope],
            }),
          )
        : []),
    ],
    isLoading: false,
    isFetching: false,
    isSuccess: true,
  }),
}));

afterEach(() => {
  cleanup();
  organize.enabled = true;
  organize.includeAccounts = false;
});

it.each([false, true])(
  "handles a saved send-only reply account without editing disabled=%s",
  (disabled) => {
    const onChange = vi.fn();
    const saved = {
      provider: "gmail" as const,
      nodeId: "email",
      credentialId: "goac_send",
      credentialSource: "native" as const,
      connectionId: "",
      disabled,
      onChange,
    };
    const { rerender } = render(
      <CredentialSourceSelector {...saved} purpose="send" />,
    );
    expect(onChange).not.toHaveBeenCalled();
    rerender(<CredentialSourceSelector {...saved} purpose="reply" />);
    if (disabled) expect(onChange).not.toHaveBeenCalled();
    else expect(onChange).toHaveBeenCalledWith("native", "");
    rerender(
      <CredentialSourceSelector
        {...saved}
        credentialId={disabled ? "goac_send" : ""}
        purpose="reply"
      />,
    );
    expect(screen.getByRole("alert").textContent).toMatch(
      /read access.*reply/i,
    );
    expect(screen.queryByText(/cannot send email/)).toBeNull();
    rerender(
      <CredentialSourceSelector
        {...saved}
        credentialId="goac_synthetic"
        purpose="organize"
      />,
    );
    expect(screen.getByRole("alert").textContent).toMatch(
      /allow email organization/i,
    );
    rerender(
      <CredentialSourceSelector
        {...saved}
        credentialId=""
        purpose="organize"
      />,
    );
    expect(screen.queryByText(/allow email organization/i)).toBeNull();
    if (!disabled) {
      cleanup();
      organize.enabled = false;
      organize.includeAccounts = true;
      const changes: string[] = [];
      const selector = () => (
        <GoogleOAuthCredentialSelector
          nodeId="organize-setting"
          value=""
          onChange={(id) => changes.push(`native:${id}`)}
          requiredScopes={[GOOGLE_GMAIL_MODIFY_SCOPE]}
          ariaLabel="Gmail account"
          additionalAccounts={{
            options: [{ id: "connected", label: "Connected account" }],
            onSelect: (id) => changes.push(`connected:${id}`),
          }}
        />
      );
      const view = render(selector());
      expect(changes).toEqual([]);
      expect(screen.getByRole("alert").textContent).toMatch(
        /organization is unavailable/i,
      );
      fireEvent.click(screen.getByRole("combobox", { name: "Gmail account" }));
      expect(screen.queryByText("Modify account")).toBeNull();
      expect(screen.queryByText("Full mail account")).toBeNull();
      fireEvent.click(screen.getByText("Connected account"));
      expect(changes).toEqual(["connected:connected"]);
      organize.enabled = true;
      view.rerender(selector());
      expect(changes).toContain("native:goac_modify");
      fireEvent.click(screen.getByRole("combobox", { name: "Gmail account" }));
      expect(screen.getByText("Modify account")).toBeTruthy();
      expect(screen.getByText("Full mail account")).toBeTruthy();
      expect(screen.getByText("Connected account")).toBeTruthy();
    }
  },
);
const props = {
  provider: "powerbi" as const,
  connectionId: "test",
  disabled: false,
  onChange: vi.fn(),
};

it.each([
  ["send", ""],
  ["reply", "goac_modify"],
  ["reply", "goac_full"],
] as const)(
  "filters native Gmail accounts for %s with saved account %s",
  (purpose, savedId) => {
    const onChange = vi.fn();
    function Selector() {
      const [credentialId, setCredentialId] = useState<string>(savedId);
      return (
        <>
          <CredentialSourceSelector
            {...props}
            provider="gmail"
            purpose={purpose}
            nodeId="email"
            credentialId={credentialId}
            credentialSource="native"
            onChange={(source, id) => {
              onChange(source, id);
              setCredentialId(id);
            }}
          />
          <output data-testid="saved-account">{credentialId}</output>
        </>
      );
    }
    render(<Selector />);
    expect(screen.getByTestId("saved-account").textContent).toBe(savedId);
    fireEvent.click(screen.getByRole("combobox", { name: "Gmail account" }));
    expect(Boolean(screen.queryByText("SYNTHETIC_SEND_ONLY"))).toBe(
      purpose === "send",
    );
    expect(screen.queryByText(/SYNTHETIC_EMAIL_LABEL/)).toBeNull();
    expect(screen.getAllByText("SYNTHETIC_MODIFY").length).toBeGreaterThan(0);
    expect(screen.getAllByText("SYNTHETIC_FULL").length).toBeGreaterThan(0);
    fireEvent.click(screen.getByText("SYNTHETIC_REPLY"));
    expect(onChange).toHaveBeenCalledWith("native", "goac_reply");
  },
);

it("does not expose native Power BI controls without a Cloud slot", () => {
  render(<CredentialSourceSelector {...props} credentialSource="native" />);
  expect(screen.getByRole("status").textContent).toContain(
    "No native fallback",
  );
  expect(document.body.textContent).not.toMatch(/nango/i);
});

it("does not mount native controls for a Nango ID without a Cloud slot", () => {
  render(<CredentialSourceSelector {...props} credentialSource="nango" />);
  expect(screen.getByRole("status").textContent).toContain(
    "No native fallback",
  );
});

it("injects the Cloud source and ID pair through PageSlots", () => {
  render(
    <PageSlotsProvider
      value={{
        brokerCredentialSelector: (value) => (
          <span>
            {value.credentialSource}:{value.connectionId}
          </span>
        ),
      }}
    >
      <CredentialSourceSelector {...props} credentialSource="nango" />
    </PageSlotsProvider>,
  );
  expect(screen.getByText("nango:test")).toBeTruthy();
});

it.each([false, true])(
  "offers native accounts for unavailable Gmail, respecting disabled=%s",
  (disabled) => {
    const onChange = vi.fn();
    render(
      <CredentialSourceSelector
        {...props}
        provider="gmail"
        nodeId="email"
        credentialId=""
        credentialSource="nango"
        disabled={disabled}
        onChange={onChange}
      />,
    );
    expect(screen.getByRole("status").textContent).toContain("unavailable");
    expect(document.body.textContent).not.toMatch(/nango/i);
    const picker = screen.getByRole("combobox", { name: "Gmail account" });
    expect((picker as HTMLButtonElement).disabled).toBe(disabled);
    expect(onChange).not.toHaveBeenCalled();
    if (!disabled) {
      fireEvent.click(picker);
      fireEvent.click(
        screen.getByText("Synthetic account (SYNTHETIC_EMAIL_LABEL)"),
      );
      expect(onChange).toHaveBeenCalledExactlyOnceWith(
        "native",
        "goac_synthetic",
      );
    }
  },
);
