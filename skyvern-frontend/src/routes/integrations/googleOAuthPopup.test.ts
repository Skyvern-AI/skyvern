import { describe, expect, it, vi } from "vitest";

import {
  closeGoogleOAuthPopupIfMarked,
  googleOAuthPopupAuthorizeUrl,
  googleOAuthPopupState,
  markGoogleOAuthPopup,
} from "./googleOAuthPopup";

describe("Google OAuth popup state", () => {
  it("marks the popup and closes it after a successful callback", () => {
    const url = googleOAuthPopupAuthorizeUrl(
      "https://accounts.google.com/o/oauth2/v2/auth?state=state_1",
      "state_1",
    );
    expect(
      googleOAuthPopupState(new URL(url).searchParams.get("state")),
    ).toEqual({
      state: "state_1",
      popup: true,
    });
    expect(() => googleOAuthPopupAuthorizeUrl(url, "other_state")).toThrow();
    const values = new Map<string, string>();
    const popup = {
      sessionStorage: {
        getItem: (key: string) => values.get(key) ?? null,
        setItem: (key: string, value: string) => values.set(key, value),
        removeItem: (key: string) => values.delete(key),
      },
      close: vi.fn(),
    };

    markGoogleOAuthPopup(popup);
    expect(closeGoogleOAuthPopupIfMarked(popup)).toBe(true);
    expect(popup.close).toHaveBeenCalledTimes(1);
    expect(values.size).toBe(0);
  });

  it("leaves a normal integrations navigation open", () => {
    expect(googleOAuthPopupState("state_1")).toEqual({
      state: "state_1",
      popup: false,
    });
    const popup = {
      sessionStorage: {
        getItem: () => null,
        setItem: vi.fn(),
        removeItem: vi.fn(),
      },
      close: vi.fn(),
    };

    expect(closeGoogleOAuthPopupIfMarked(popup)).toBe(false);
    expect(popup.close).not.toHaveBeenCalled();
    let closed = false;
    const crossOriginPopup = {
      sessionStorage: { ...popup.sessionStorage, getItem: () => null },
      close: () => {
        closed = true;
      },
    };
    expect(closeGoogleOAuthPopupIfMarked(crossOriginPopup, true)).toBe(true);
    expect(closed).toBe(true);
  });
});
