import { useConnectedAccountStore } from "@/components/google-account/connectedAccountStore";
import { useEffect, useRef, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import {
  googleReconnectToast,
  broadcastGoogleOAuthCredentialsChanged,
  extractApiErrorMessage,
  useGoogleOAuthCredentials,
} from "@/hooks/useGoogleOAuthCredentials";
import { useToast } from "@/components/ui/use-toast";
import {
  clearStoredGoogleOAuthIntegrationIdForState,
  getStoredGoogleOAuthIntegrationIdForState,
} from "./googleOAuth";
import {
  closeGoogleOAuthPopupIfMarked,
  googleOAuthPopupState,
} from "./googleOAuthPopup";
import { broadcastGooglePopupResult } from "@/hooks/useGoogleConnectInPlace";

function GoogleOAuthCallback() {
  const [searchParams] = useSearchParams();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { submitOAuthCallbackAsync } = useGoogleOAuthCredentials();
  const { toast } = useToast();
  const [popupError, setPopupError] = useState<string | null>(null);
  const ranRef = useRef(false);

  useEffect(() => {
    if (ranRef.current) return;
    ranRef.current = true;

    const { state, popup } = googleOAuthPopupState(searchParams.get("state"));
    const closePopup = () => closeGoogleOAuthPopupIfMarked(window, popup);
    const bouncedCredentialId = searchParams.get("credential_id");
    const isNew = searchParams.get("is_new") === "1";
    const showResult = (id: string, created: boolean) => {
      if (created) useConnectedAccountStore.getState().open(id);
      else toast(googleReconnectToast);
    };
    const bouncedSuccess = searchParams.get("success") === "1";
    const storedIntegrationId = state
      ? getStoredGoogleOAuthIntegrationIdForState(state)
      : null;

    // A hosted callback exchanges the code, then returns the popup to its
    // original app origin. Back on that origin, sessionStorage and
    // BroadcastChannel address the studio tab that opened the popup.
    if (
      bouncedCredentialId &&
      bouncedSuccess &&
      (storedIntegrationId || popup)
    ) {
      if (state) {
        clearStoredGoogleOAuthIntegrationIdForState(state);
      }
      queryClient.invalidateQueries({ queryKey: ["googleOAuthCredentials"] });
      broadcastGoogleOAuthCredentialsChanged();
      if (state) broadcastGooglePopupResult(state, bouncedCredentialId, isNew);
      if (!closePopup()) {
        showResult(bouncedCredentialId, isNew);
        navigate("/integrations", { replace: true });
      }
      return;
    }

    const finish = async () => {
      const error = searchParams.get("error");
      const code = searchParams.get("code");

      if (error) {
        toast({
          title: "Google connection cancelled",
          description: error,
          variant: "destructive",
        });
        if (!closePopup()) {
          navigate("/integrations", { replace: true });
        }
        return;
      }
      if (!code || !state) {
        toast({
          title: "Missing OAuth parameters",
          description: "The callback URL was missing a code or state value.",
          variant: "destructive",
        });
        // A bounce whose state this tab never stored is not this popup's consent.
        if (bouncedCredentialId || !closePopup()) {
          navigate("/integrations", { replace: true });
        }
        return;
      }

      try {
        const response = await submitOAuthCallbackAsync({ code, state });
        queryClient.invalidateQueries({ queryKey: ["googleOAuthCredentials"] });
        if (!popup) showResult(response.credential.id, !response.is_reconnect);
        if (storedIntegrationId || popup)
          broadcastGooglePopupResult(
            state,
            response.credential.id,
            !response.is_reconnect,
          );
      } catch (error) {
        // The callback mutation's onError already reports the failure.
        if (popup) {
          setPopupError(
            extractApiErrorMessage(error, "Failed to connect Google account"),
          );
          return;
        }
      } finally {
        clearStoredGoogleOAuthIntegrationIdForState(state);
      }
      if (!closePopup()) {
        navigate("/integrations", { replace: true });
      }
    };

    void finish();
  }, [searchParams, navigate, queryClient, submitOAuthCallbackAsync, toast]);

  return (
    <div className="flex min-h-[40vh] items-center justify-center">
      <p
        role={popupError ? "alert" : undefined}
        className="text-sm text-muted-foreground"
      >
        {popupError ?? "Finishing Google connection..."}
      </p>
    </div>
  );
}

export { GoogleOAuthCallback };
