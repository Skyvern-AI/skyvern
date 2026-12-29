// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

const { diagnosticsState } = vi.hoisted(() => ({
  diagnosticsState: {
    data: { status: "missing_api_key" as const },
    error: null,
    isLoading: false,
    refetch: vi.fn(),
  },
}));

vi.mock("@/hooks/useAuthDiagnostics", () => ({
  useAuthDiagnostics: () => diagnosticsState,
}));

import { useAuthIssueStore } from "@/store/AuthIssueStore";

import { SelfHealApiKeyBanner } from "./SelfHealApiKeyBanner";

afterEach(() => {
  cleanup();
  useAuthIssueStore.getState().clearUiSessionFailure();
  vi.clearAllMocks();
});

describe("SelfHealApiKeyBanner", () => {
  it("directs the operator to the CLI without offering browser repair", () => {
    render(<SelfHealApiKeyBanner />);

    screen.getByText("skyvern doctor --fix");
    expect(
      screen.queryByRole("button", { name: "Regenerate API key" }),
    ).toBeNull();
  });

  it("explains an unsupported sign-in instead of the credential it left missing", () => {
    useAuthIssueStore.getState().reportUiSessionFailure({
      statusCode: 401,
      reason: "sign_in_not_supported",
      detail: "Unset OIDC_ISSUER_URL",
    });

    render(<SelfHealApiKeyBanner />);

    screen.getByText("This Skyvern server does not support sign-in");
    screen.getByText("Unset OIDC_ISSUER_URL");
    expect(screen.queryByText("UI credential missing")).toBeNull();
    expect(screen.queryByText("skyvern doctor --fix")).toBeNull();
  });
});
