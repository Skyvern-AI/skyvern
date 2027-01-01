import { describe, expect, it, vi } from "vitest";
import type { GoogleOAuthCredential } from "@/api/types";
import {
  attemptedGoogleOAuthIntegrationScopes,
  credentialsWithActionFit,
  getGoogleOAuthCredentialScopesGranted,
  getGoogleOAuthCredentialScopesRequested,
  hasGoogleOAuthCredentialScopes,
  normalizeGoogleOAuthScopes,
  safePostCredentialsInvalidate,
} from "./useGoogleOAuthCredentials";

const baseCredential: GoogleOAuthCredential = {
  id: "credential_1",
  organization_id: "org_1",
  credential_name: "Google",
  created_at: "2026-01-01T00:00:00Z",
  modified_at: "2026-01-01T00:00:00Z",
};

describe("Google OAuth credential scope helpers", () => {
  it("normalizes array and string scope payloads", () => {
    expect(normalizeGoogleOAuthScopes(["scope:a", "scope:b"])).toEqual([
      "scope:a",
      "scope:b",
    ]);
    expect(normalizeGoogleOAuthScopes("scope:a scope:b,scope:c")).toEqual([
      "scope:a",
      "scope:b",
      "scope:c",
    ]);
  });

  it("falls back to legacy string scopes when scopes_granted is absent", () => {
    expect(
      getGoogleOAuthCredentialScopesGranted({
        ...baseCredential,
        scopes: "https://www.googleapis.com/auth/gmail.readonly openid",
      }),
    ).toEqual(["https://www.googleapis.com/auth/gmail.readonly", "openid"]);
  });

  it("prefers scopes_granted over legacy scopes", () => {
    expect(
      getGoogleOAuthCredentialScopesGranted({
        ...baseCredential,
        scopes_granted: ["new:scope"],
        scopes: "legacy:scope",
      }),
    ).toEqual(["new:scope"]);
  });

  it("normalizes requested scopes", () => {
    expect(
      getGoogleOAuthCredentialScopesRequested({
        ...baseCredential,
        scopes_requested: "requested:a requested:b",
      }),
    ).toEqual(["requested:a", "requested:b"]);
  });

  it("attributes an attempt by requested scopes before cumulative granted scopes", () => {
    const credential = {
      ...baseCredential,
      scopes_requested: ["gmail"],
      scopes_granted: ["gmail", "sheets"],
    };

    expect(attemptedGoogleOAuthIntegrationScopes(credential, ["gmail"])).toBe(
      true,
    );
    expect(attemptedGoogleOAuthIntegrationScopes(credential, ["sheets"])).toBe(
      false,
    );
  });

  it("falls back to capability scopes when requested scopes are absent", () => {
    const noHistory = { ...baseCredential, scopes_granted: ["sheets"] };

    expect(attemptedGoogleOAuthIntegrationScopes(noHistory, ["sheets"])).toBe(
      true,
    );
    expect(
      attemptedGoogleOAuthIntegrationScopes(
        noHistory,
        ["sheets", "drive.metadata"],
        ["sheets"],
      ),
    ).toBe(true);
    expect(
      attemptedGoogleOAuthIntegrationScopes(noHistory, [
        "sheets",
        "drive.metadata",
      ]),
    ).toBe(false);
  });

  it("separates Sheets attempts from grants and checks Gmail read scopes", () => {
    const partiallyGranted = {
      ...baseCredential,
      scopes_requested: ["sheets", "drive.metadata"],
      scopes_granted: ["drive.metadata"],
    };

    expect(
      attemptedGoogleOAuthIntegrationScopes(partiallyGranted, [
        "sheets",
        "drive.metadata",
      ]),
    ).toBe(true);
    expect(
      hasGoogleOAuthCredentialScopes(partiallyGranted, [
        "sheets",
        "drive.metadata",
      ]),
    ).toBe(false);

    const read = "https://www.googleapis.com/auth/gmail.readonly";
    const send = "https://www.googleapis.com/auth/gmail.send";
    for (const scope of [
      read,
      "https://www.googleapis.com/auth/gmail.modify",
      "https://mail.google.com/",
    ]) {
      const credential = { ...baseCredential, scopes_granted: [scope] };
      expect(hasGoogleOAuthCredentialScopes(credential, [read])).toBe(true);
      expect(hasGoogleOAuthCredentialScopes(credential, [read, send])).toBe(
        false,
      );
      expect(
        hasGoogleOAuthCredentialScopes(
          { ...credential, scopes_granted: [scope, send] },
          [read, send],
        ),
      ).toBe(true);
    }
    expect(
      hasGoogleOAuthCredentialScopes(
        { ...baseCredential, scopes_granted: [send] },
        [read],
      ),
    ).toBe(false);
    for (const scope of [
      "https://www.googleapis.com/auth/gmail.modify",
      "https://mail.google.com/",
    ]) {
      const account = { ...baseCredential, scopes_granted: [scope] };
      expect(
        hasGoogleOAuthCredentialScopes(account, [
          "https://www.googleapis.com/auth/gmail.modify",
        ]),
      ).toBe(true);
    }
    expect(
      hasGoogleOAuthCredentialScopes(
        {
          ...baseCredential,
          scopes_granted: ["https://www.googleapis.com/auth/gmail.readonly"],
        },
        ["https://www.googleapis.com/auth/gmail.modify"],
      ),
    ).toBe(false);
  });
});

describe("credentialsWithActionFit", () => {
  it("puts each account's server fit on that account only", () => {
    const other = { ...baseCredential, id: "credential_2" };
    const { credentials, gmailOrganizeAvailable } = credentialsWithActionFit({
      credentials: [baseCredential, other],
      gmail_organize_available: true,
      action_fit: { credential_1: { "gmail.send_email": "no" } },
    });
    const [first, second] = credentials;
    expect(gmailOrganizeAvailable).toBe(true);
    expect(first?.action_fit).toEqual({ "gmail.send_email": "no" });
    expect(second?.action_fit).toBeUndefined();
    expect(first?.gmail_organize_available).toBe(true);
    expect(second?.gmail_organize_available).toBe(true);
    expect(
      credentialsWithActionFit({
        credentials: [],
        gmail_organize_available: false,
      }),
    ).toEqual({ credentials: [], gmailOrganizeAvailable: false });
  });
});

describe("safePostCredentialsInvalidate", () => {
  it("posts on a live channel", () => {
    const postMessage = vi.fn();
    safePostCredentialsInvalidate({ postMessage });
    expect(postMessage).toHaveBeenCalledWith("invalidate");
  });

  it("no-ops when the channel is null", () => {
    expect(() => safePostCredentialsInvalidate(null)).not.toThrow();
  });

  it("swallows errors from a disposed channel", () => {
    const postMessage = vi.fn(() => {
      throw new DOMException("channel is closed", "InvalidStateError");
    });
    expect(() => safePostCredentialsInvalidate({ postMessage })).not.toThrow();
    expect(postMessage).toHaveBeenCalledWith("invalidate");
  });

  it("rethrows unexpected postMessage errors", () => {
    const postMessage = vi.fn(() => {
      throw new Error("unexpected broadcast failure");
    });

    expect(() => safePostCredentialsInvalidate({ postMessage })).toThrow(
      "unexpected broadcast failure",
    );
  });
});
