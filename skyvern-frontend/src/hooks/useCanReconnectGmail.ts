import type { GoogleOAuthCredential } from "@/api/types";
import { useHasCapability } from "@/store/PageSlots";
import {
  googleCredentialHasGmailCapability,
  isGoogleOAuthCredentialActive,
  useGoogleOAuthCredentials,
} from "./useGoogleOAuthCredentials";

// The server lets only the person who connected an account reconnect it.
export function isTeammatesGoogleAccount(
  credential: GoogleOAuthCredential,
): boolean {
  return credential.connected_by_you === false && Boolean(credential.shared_by);
}

// A run doesn't say which Gmail it lost, so any lost one that this person can reconnect counts.
export function useCanReconnectGmail(enabled: boolean): boolean {
  const isAdmin = useHasCapability("google_oauth.authorize");
  const { credentials, isSuccess } = useGoogleOAuthCredentials({
    enabled: enabled && isAdmin,
  });
  if (!enabled || !isAdmin) return false;
  return (
    !isSuccess ||
    credentials.some(
      (credential) =>
        googleCredentialHasGmailCapability(credential) &&
        !isGoogleOAuthCredentialActive(credential) &&
        !isTeammatesGoogleAccount(credential),
    )
  );
}
