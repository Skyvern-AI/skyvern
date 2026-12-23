import { useEffect, useRef } from "react";
import type { GoogleOAuthScopeProfile } from "@/api/types";
import { useToast } from "@/components/ui/use-toast";
import {
  buildGoogleOAuthRedirectUri,
  getGoogleOAuthAppOrigin,
  storeGoogleOAuthIntegrationIdForState,
} from "@/routes/integrations/googleOAuth";
import {
  googleOAuthPopupAuthorizeUrl,
  markGoogleOAuthPopup,
} from "@/routes/integrations/googleOAuthPopup";
import { useConnectOnWebsite, type WebsitePage } from "./useConnectOnWebsite";
import {
  googleAccountConnectedToast,
  useGoogleOAuthCredentials,
} from "./useGoogleOAuthCredentials";

const CHANNEL = "skyvern:google-oauth-popup-result";

export function broadcastGooglePopupResult(
  state: string,
  credentialId: string,
  shared = false,
) {
  if (typeof BroadcastChannel === "undefined") return;
  try {
    const channel = new BroadcastChannel(CHANNEL);
    channel.postMessage({ state, credentialId, shared });
    channel.close();
  } catch {
    // Some browsers disable cross-tab messaging; the connection itself still succeeds.
  }
}

export function useGoogleConnectInPlace(
  onConnected: (id: string) => void,
  websitePage?: WebsitePage,
) {
  const { startAuthorize } = useGoogleOAuthCredentials({ enabled: false });
  const { toast } = useToast();
  const connectOnWebsite = useConnectOnWebsite();
  const pending = useRef<{ state: string; credentialId?: string } | null>(null);
  const channelReady = useRef(false);
  const callback = useRef(onConnected);
  callback.current = onConnected;

  useEffect(() => {
    if (typeof BroadcastChannel === "undefined") return;
    let channel: BroadcastChannel;
    try {
      channel = new BroadcastChannel(CHANNEL);
    } catch {
      return;
    }
    channelReady.current = true;
    channel.onmessage = (event: MessageEvent<unknown>) => {
      const result = event.data as {
        state?: unknown;
        credentialId?: unknown;
        shared?: unknown;
      } | null;
      if (
        !pending.current ||
        result?.state !== pending.current.state ||
        typeof result.credentialId !== "string" ||
        (pending.current.credentialId &&
          result.credentialId !== pending.current.credentialId)
      )
        return;
      pending.current = null;
      if (result.shared === true) toast(googleAccountConnectedToast(true));
      callback.current(result.credentialId);
    };
    return () => {
      channelReady.current = false;
      channel.close();
    };
  }, [toast]);

  const connect = async (request: {
    integrationId: string;
    scopeProfile: GoogleOAuthScopeProfile;
    credentialId?: string;
    setAccount?: boolean;
  }) => {
    if (connectOnWebsite("Google", websitePage)) return;
    if (!channelReady.current) {
      toast({
        title: "Google sign-in is unavailable in this browser",
        variant: "destructive",
      });
      return;
    }
    const popup = window.open("", "_blank", "popup,width=600,height=760");
    if (!popup) {
      toast({
        title: "Allow popups to connect your Google account",
        variant: "destructive",
      });
      return;
    }
    markGoogleOAuthPopup(popup);
    popup.opener = null;
    pending.current = null;
    try {
      const response = await startAuthorize({
        redirect_uri: buildGoogleOAuthRedirectUri(),
        app_origin: getGoogleOAuthAppOrigin(),
        scope_profile: request.scopeProfile,
        credential_id: request.credentialId,
        set_account: request.setAccount,
      });
      pending.current = {
        state: response.state,
        credentialId: response.credential_id ?? request.credentialId,
      };
      storeGoogleOAuthIntegrationIdForState(
        response.state,
        request.integrationId,
        popup,
      );
      popup.location.assign(
        googleOAuthPopupAuthorizeUrl(response.authorize_url, response.state),
      );
    } catch {
      pending.current = null;
      popup.close();
    }
  };
  return { connect };
}
