const GOOGLE_OAUTH_POPUP_STORAGE_KEY = "skyvern:google-oauth-popup";
const GOOGLE_OAUTH_POPUP_STATE_SUFFIX = ".skyvern-popup";

export function googleOAuthPopupAuthorizeUrl(
  authorizeUrl: string,
  state: string,
): string {
  const url = new URL(authorizeUrl);
  if (url.searchParams.get("state") !== state) {
    throw new Error("Google OAuth state does not match the authorization URL");
  }
  url.searchParams.set("state", `${state}${GOOGLE_OAUTH_POPUP_STATE_SUFFIX}`);
  return url.toString();
}

export function googleOAuthPopupState(state: string | null): {
  state: string | null;
  popup: boolean;
} {
  const popup = Boolean(state?.endsWith(GOOGLE_OAUTH_POPUP_STATE_SUFFIX));
  // The suffix is only a window hint; the original state is still validated by the server.
  return {
    state:
      popup && state
        ? state.slice(0, -GOOGLE_OAUTH_POPUP_STATE_SUFFIX.length)
        : state,
    popup,
  };
}

type GoogleOAuthPopupWindow = Pick<Window, "close"> & {
  sessionStorage: Pick<Storage, "getItem" | "setItem" | "removeItem">;
};

export function markGoogleOAuthPopup(
  popup: Pick<GoogleOAuthPopupWindow, "sessionStorage">,
): void {
  try {
    popup.sessionStorage.setItem(GOOGLE_OAUTH_POPUP_STORAGE_KEY, "1");
  } catch {
    // Storage is best effort. OAuth can still finish in the integrations page.
  }
}

export function closeGoogleOAuthPopupIfMarked(
  popup: GoogleOAuthPopupWindow = window,
  popupState = false,
): boolean {
  try {
    if (popupState) {
      popup.close();
      return true;
    }
    if (popup.sessionStorage.getItem(GOOGLE_OAUTH_POPUP_STORAGE_KEY) !== "1") {
      return false;
    }
    popup.sessionStorage.removeItem(GOOGLE_OAUTH_POPUP_STORAGE_KEY);
    popup.close();
    return true;
  } catch {
    return false;
  }
}
