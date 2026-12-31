import { useConnectedAccountStore } from "@/components/google-account/connectedAccountStore";
import { createElement, useEffect, useRef } from "react";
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
  googleReconnectToast,
  useGoogleOAuthCredentials,
} from "./useGoogleOAuthCredentials";

const CHANNEL = "skyvern:google-oauth-popup-result";

export function broadcastGooglePopupResult(
  state: string,
  credentialId: string,
  isNew = false,
) {
  if (typeof BroadcastChannel === "undefined") return;
  try {
    const channel = new BroadcastChannel(CHANNEL);
    channel.postMessage({ state, credentialId, isNew });
    channel.close();
  } catch {
    // Some browsers disable cross-tab messaging; the connection itself still succeeds.
  }
}

export function useGoogleConnectInPlace(
  onConnected?: (id: string) => void,
  websitePage?: WebsitePage,
) {
  const { startAuthorize, invalidateCredentials } = useGoogleOAuthCredentials({
    enabled: false,
  });
  const { toast } = useToast();
  const connectOnWebsite = useConnectOnWebsite();
  const latestAttempt = useRef(0);
  const mounted = useRef(true);
  const callback = useRef(onConnected);
  callback.current = onConnected;
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  const fallback = createElement(
    "a",
    {
      href: "/integrations",
      target: "_blank",
      rel: "noreferrer",
      className: "underline",
    },
    "Integrations",
  );
  const connect = async (request: {
    integrationId: string;
    // Left out, a reconnect asks only for the access that the account already has.
    scopeProfile?: GoogleOAuthScopeProfile;
    credentialId?: string;
    setAccount?: boolean;
    // Called also when the component is gone, or has started another sign-in.
    onConnected?: (id: string) => void;
  }) => {
    if (connectOnWebsite("Google", websitePage)) return;
    let channel: BroadcastChannel;
    try {
      channel = new BroadcastChannel(CHANNEL);
    } catch {
      toast({
        title: "Google sign-in is unavailable in this browser",
        description: fallback,
        variant: "destructive",
      });
      return;
    }
    const popup = window.open("", "_blank", "popup,width=600,height=760");
    if (!popup) {
      channel.close();
      toast({
        title: "Allow popups to connect your Google account",
        description: fallback,
        variant: "destructive",
      });
      return;
    }
    markGoogleOAuthPopup(popup);
    popup.opener = null;
    const attempt = ++latestAttempt.current;
    try {
      const response = await startAuthorize({
        redirect_uri: buildGoogleOAuthRedirectUri(),
        app_origin: getGoogleOAuthAppOrigin(),
        scope_profile: request.scopeProfile,
        credential_id: request.credentialId,
        set_account: request.setAccount,
      });
      if (attempt !== latestAttempt.current) {
        popup.close();
        channel.close();
        return;
      }
      const expectedId = response.credential_id ?? request.credentialId;
      // It outlives the picker: a person who closed the step during the sign-in still gets the account's card.
      channel.onmessage = (event: MessageEvent<unknown>) => {
        const result = event.data as {
          state?: unknown;
          credentialId?: unknown;
          isNew?: unknown;
        } | null;
        if (
          result?.state !== response.state ||
          typeof result.credentialId !== "string" ||
          (expectedId && result.credentialId !== expectedId)
        )
          return;
        channel.close();
        void invalidateCredentials();
        if (result.isNew === true)
          useConnectedAccountStore.getState().open(result.credentialId);
        else toast(googleReconnectToast);
        request.onConnected?.(result.credentialId);
        if (mounted.current && attempt === latestAttempt.current)
          callback.current?.(result.credentialId);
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
      popup.close();
      channel.close();
    }
  };
  return { connect };
}
