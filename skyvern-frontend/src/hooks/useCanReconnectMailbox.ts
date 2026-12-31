import type { MailboxProvider } from "@/api/types";
import { useHasCapability } from "@/store/PageSlots";
import { MICROSOFT_MAIL_REQUIRED_SCOPES } from "@/util/microsoftScopes";
import {
  googleCredentialHasGmailCapability,
  isColleaguesGoogleAccount,
  isGoogleOAuthCredentialActive,
  useGoogleOAuthCredentials,
} from "./useGoogleOAuthCredentials";
import {
  hasMicrosoftOAuthCredentialScopes,
  isMicrosoftOAuthCredentialActive,
  useMicrosoftOAuthCredentials,
} from "./useMicrosoftOAuthCredentials";
import { isTeammatesMicrosoftAccount } from "./useMicrosoftReconnectPolicy";

export function useMailboxCredentials(provider: MailboxProvider | null) {
  const isAdmin = useHasCapability(
    provider === "outlook"
      ? "microsoft_oauth.authorize"
      : "google_oauth.authorize",
  );
  const gmail = useGoogleOAuthCredentials({
    enabled: provider === "gmail" && isAdmin,
  });
  const outlook = useMicrosoftOAuthCredentials({
    enabled: provider === "outlook" && isAdmin,
  });
  const { credentials, isSuccess } = provider === "outlook" ? outlook : gmail;
  const isTeammates =
    provider === "outlook"
      ? isTeammatesMicrosoftAccount
      : isColleaguesGoogleAccount;
  return { isAdmin, credentials, isSuccess, isTeammates };
}

// A run doesn't say which account it lost, so any lost one that this person can reconnect counts.
export function useCanReconnectMailbox(
  provider: MailboxProvider | null,
): boolean {
  const { isAdmin, credentials, isSuccess, isTeammates } =
    useMailboxCredentials(provider);
  if (!provider || !isAdmin) return false;
  return (
    !isSuccess ||
    credentials.some(
      (credential) =>
        !isTeammates(credential) &&
        (provider === "outlook"
          ? hasMicrosoftOAuthCredentialScopes(
              credential,
              MICROSOFT_MAIL_REQUIRED_SCOPES,
            ) && !isMicrosoftOAuthCredentialActive(credential)
          : googleCredentialHasGmailCapability(credential) &&
            !isGoogleOAuthCredentialActive(credential)),
    )
  );
}
