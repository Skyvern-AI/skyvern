import { useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { getClient } from "@/api/AxiosClient";
import type {
  MicrosoftOAuthCredential,
  MicrosoftOAuthCredentialListResponse,
  MicrosoftOAuthScopeProfile,
} from "@/api/types";
import { MICROSOFT_MAIL_ORGANIZE_SCOPES } from "@/util/microsoftScopes";
import { useToast } from "@/components/ui/use-toast";
import { buildOAuthRedirectUri } from "@/routes/integrations/googleOAuth";
import { googleOAuthPopupAuthorizeUrl } from "@/routes/integrations/googleOAuthPopup";
import { useConnectOnWebsite } from "./useConnectOnWebsite";
import { useCredentialGetter } from "./useCredentialGetter";
import {
  hasMicrosoftOAuthCredentialScopes,
  isMicrosoftOAuthCredentialActive,
  microsoftAccountConnectedToast,
  microsoftCredentialsWithActionFit,
  MICROSOFT_MAIL_REQUIRED_SCOPES,
  useMicrosoftOAuthCredentials,
} from "./useMicrosoftOAuthCredentials";
import {
  addedMailPermission,
  useMicrosoftReconnectPolicy,
  useSharesMicrosoftAccounts,
} from "./useMicrosoftReconnectPolicy";

const CHANNEL = "skyvern:microsoft-oauth-popup-result";
const POPUP_KEY = "skyvern:microsoft-oauth-popup";
const MISSING_IDENTITY =
  "This Microsoft connection has no recorded account identity.";
export const MICROSOFT_NEW_CONNECTION_REQUIRED = `${MISSING_IDENTITY} Create a new connection instead.`;

export function isMicrosoftReconnectUnavailable(error: unknown): boolean {
  const response = (
    error as { response?: { status?: number; data?: { detail?: unknown } } }
  )?.response;
  return (
    response?.status === 409 &&
    typeof response.data?.detail === "string" &&
    response.data.detail.startsWith(MISSING_IDENTITY)
  );
}

export function closeMicrosoftOAuthPopupIfMarked(
  state?: string,
  credentialId?: string,
  popupState = false,
): boolean {
  try {
    if (!popupState && sessionStorage.getItem(POPUP_KEY) !== "1") return false;
    sessionStorage.removeItem(POPUP_KEY);
    if (state) broadcastMicrosoftPopupResult(state, credentialId);
    window.close();
    return true;
  } catch {
    return false;
  }
}

export function broadcastMicrosoftPopupResult(
  state: string,
  credentialId?: string,
) {
  try {
    const channel = new BroadcastChannel(CHANNEL);
    channel.postMessage({ state, credentialId });
    channel.close();
  } catch {
    // The account remains connected even when cross-tab messaging is unavailable.
  }
}

export function useMicrosoftConnectInPlace(
  onConnected: (id: string, credential: MicrosoftOAuthCredential) => void,
  onReconnectUnavailable?: (id: string) => void,
) {
  const { startAuthorize } = useMicrosoftOAuthCredentials({ enabled: false });
  const queryClient = useQueryClient();
  const credentialGetter = useCredentialGetter();
  const { toast } = useToast();
  const connectOnWebsite = useConnectOnWebsite();
  const pending = useRef<{
    state: string;
    credentialId?: string;
    requiredScopes: readonly string[];
  } | null>(null);
  const attempt = useRef(0);
  const channelReady = useRef(false);
  const callback = useRef(onConnected);
  const reconnectUnavailable = useRef(onReconnectUnavailable);
  const closeTimer = useRef<ReturnType<typeof setInterval> | null>(null);
  const failureTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const [waiting, setWaiting] = useState(false);
  const [unconfirmed, setUnconfirmed] = useState<{
    credential: MicrosoftOAuthCredential;
    scopeProfile: MicrosoftOAuthScopeProfile;
    requiredScopes: readonly string[];
  } | null>(null);
  const reconnectPolicy = useMicrosoftReconnectPolicy();
  const sharesAccounts = useRef(false);
  sharesAccounts.current = useSharesMicrosoftAccounts();
  callback.current = onConnected;
  reconnectUnavailable.current = onReconnectUnavailable;

  useEffect(() => {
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
      } | null;
      if (
        pending.current &&
        result?.state === pending.current.state &&
        result.credentialId === undefined
      ) {
        pending.current = null;
        setWaiting(false);
        toast({
          title: "Microsoft sign-in was not completed",
          variant: "destructive",
        });
        return;
      }
      if (
        !pending.current ||
        result?.state !== pending.current.state ||
        typeof result.credentialId !== "string" ||
        (pending.current.credentialId &&
          result.credentialId !== pending.current.credentialId)
      )
        return;
      const { requiredScopes, credentialId: reconnectedId } = pending.current;
      pending.current = null;
      const credentialId = result.credentialId;
      const currentAttempt = attempt.current;
      void (async () => {
        try {
          const client = await getClient(credentialGetter);
          const response = await client.get(
            "/microsoft/oauth/credentials?include_email=true",
          );
          const data = response.data as MicrosoftOAuthCredentialListResponse;
          const credential = data.credentials.find(
            (item) => item.id === credentialId,
          );
          if (currentAttempt !== attempt.current) return;
          if (
            credential &&
            isMicrosoftOAuthCredentialActive(credential) &&
            hasMicrosoftOAuthCredentialScopes(credential, requiredScopes)
          ) {
            await queryClient.cancelQueries({
              queryKey: ["microsoftOAuthCredentials"],
            });
            if (currentAttempt !== attempt.current) return;
            queryClient.setQueryData(
              ["microsoftOAuthCredentials", "includeEmail"],
              microsoftCredentialsWithActionFit(data),
            );
            void queryClient.invalidateQueries({
              queryKey: ["microsoftOAuthCredentials"],
              predicate: (query) =>
                query.queryKey[1] !== "includeEmail" ||
                query.queryKey.length > 2,
            });
            if (
              sharesAccounts.current &&
              credential.is_shared &&
              !reconnectedId
            )
              toast(microsoftAccountConnectedToast(true));
            callback.current(credentialId, credential);
          } else {
            toast({
              title: "Could not verify the connected Microsoft account",
              variant: "destructive",
            });
          }
        } catch {
          toast({
            title: "Could not verify the connected Microsoft account",
            variant: "destructive",
          });
        }
      })();
    };
    return () => {
      if (closeTimer.current) clearInterval(closeTimer.current);
      if (failureTimer.current) clearTimeout(failureTimer.current);
      attempt.current += 1;
      pending.current = null;
      channelReady.current = false;
      channel.close();
    };
  }, [credentialGetter, queryClient, toast]);

  const start = async (
    credentialId: string | undefined,
    scopeProfile: MicrosoftOAuthScopeProfile,
    requiredScopes: readonly string[],
  ) => {
    if (connectOnWebsite("Microsoft")) return;
    if (!channelReady.current) {
      toast({
        title: "Microsoft sign-in is unavailable in this browser",
        variant: "destructive",
      });
      return;
    }
    const popup = window.open("", "_blank", "popup,width=600,height=760");
    if (!popup) {
      toast({
        title: "Allow popups to connect your Microsoft account",
        variant: "destructive",
      });
      return;
    }
    const currentAttempt = ++attempt.current;
    if (closeTimer.current) clearInterval(closeTimer.current);
    if (failureTimer.current) clearTimeout(failureTimer.current);
    pending.current = null;
    try {
      popup.sessionStorage.setItem(POPUP_KEY, "1");
    } catch {
      popup.close();
      toast({
        title: "Microsoft sign-in is unavailable in this browser",
        variant: "destructive",
      });
      return;
    }
    popup.opener = null;
    setWaiting(true);
    try {
      const response = await startAuthorize({
        redirect_uri: buildOAuthRedirectUri("/integrations/microsoft/callback"),
        app_origin: window.location.origin,
        scope_profile: scopeProfile,
        credential_id: credentialId,
      });
      if (currentAttempt !== attempt.current) {
        popup.close();
        setWaiting(false);
        return;
      }
      pending.current = {
        state: response.state,
        credentialId,
        requiredScopes:
          scopeProfile === "outlook_mail_organize"
            ? MICROSOFT_MAIL_ORGANIZE_SCOPES
            : requiredScopes,
      };
      const authorizeUrl = googleOAuthPopupAuthorizeUrl(
        response.authorize_url,
        response.state,
      );
      closeTimer.current = setInterval(() => {
        if (!popup.closed) return;
        if (closeTimer.current) clearInterval(closeTimer.current);
        closeTimer.current = null;
        setWaiting(false);
        failureTimer.current = setTimeout(() => {
          if (currentAttempt !== attempt.current || !pending.current) return;
          pending.current = null;
          toast({
            title: "Microsoft sign-in was not completed",
            variant: "destructive",
          });
        }, 500);
      }, 500);
      popup.location.assign(authorizeUrl);
    } catch (error) {
      if (
        currentAttempt === attempt.current &&
        credentialId &&
        isMicrosoftReconnectUnavailable(error)
      ) {
        reconnectUnavailable.current?.(credentialId);
      }
      if (currentAttempt === attempt.current) {
        pending.current = null;
        setWaiting(false);
      }
      popup.close();
    }
  };
  const connect = async (
    credential?: MicrosoftOAuthCredential,
    scopeProfile: MicrosoftOAuthScopeProfile = "outlook_mail",
    requiredScopes: readonly string[] = MICROSOFT_MAIL_REQUIRED_SCOPES,
  ) => {
    if (credential && reconnectPolicy(credential, scopeProfile) === "confirm") {
      setUnconfirmed({ credential, scopeProfile, requiredScopes });
      return;
    }
    await start(credential?.id, scopeProfile, requiredScopes);
  };
  return {
    connect,
    waiting,
    // Props for SharedMailboxPermissionDialog, which every caller renders.
    confirmation: {
      permission:
        unconfirmed &&
        addedMailPermission(unconfirmed.credential, unconfirmed.scopeProfile),
      onCancel: () => setUnconfirmed(null),
      onConfirm: () => {
        if (!unconfirmed) return;
        setUnconfirmed(null);
        void start(
          unconfirmed.credential.id,
          unconfirmed.scopeProfile,
          unconfirmed.requiredScopes,
        );
      },
    },
  };
}
