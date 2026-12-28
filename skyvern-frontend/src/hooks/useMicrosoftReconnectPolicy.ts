import type {
  MicrosoftOAuthCredential,
  MicrosoftOAuthScopeProfile,
} from "@/api/types";
import { useHasCapability, usePageSlots } from "@/store/PageSlots";
import { hasMicrosoftOAuthCredentialScopes } from "./useMicrosoftOAuthCredentials";

export type AddedMailPermission = "send" | "organize" | "send_organize";

// "confirm": every run of the organization gains the permission. "personal_first": the server refuses to add it.
export type MicrosoftReconnectPolicy =
  | "allowed"
  | "confirm"
  | "personal_first"
  | "not_yours";

export function addedMailPermission(
  credential: MicrosoftOAuthCredential,
  scopeProfile: MicrosoftOAuthScopeProfile,
): AddedMailPermission | null {
  const adds = (profiles: string[], scope: string) =>
    profiles.includes(scopeProfile) &&
    !hasMicrosoftOAuthCredentialScopes(credential, [scope]);
  const send = adds(
    ["outlook_mail_send", "outlook_mail_send_organize"],
    "Mail.Send",
  );
  const organize = adds(
    ["outlook_mail_organize", "outlook_mail_send_organize"],
    "Mail.ReadWrite",
  );
  if (send && organize) return "send_organize";
  return send ? "send" : organize ? "organize" : null;
}

// Only the person who connected an account may reconnect it, or anyone while a shared one has no recorded owner.
export function isTeammatesMicrosoftAccount(
  credential: MicrosoftOAuthCredential,
): boolean {
  return credential.connected_by_you === false && Boolean(credential.shared_by);
}

// False in a personal workspace and in the open-source app, which have nobody to share an account with.
export function useSharesMicrosoftAccounts(): boolean {
  const { permissions } = usePageSlots();
  return (
    permissions !== undefined &&
    !(
      permissions.status === "unavailable" && permissions.personalWorkspaceOwner
    )
  );
}

export function useMicrosoftReconnectPolicy() {
  const canShare = useHasCapability("microsoft_oauth.share");
  const sharesAccounts = useSharesMicrosoftAccounts();
  return (
    credential: MicrosoftOAuthCredential,
    scopeProfile: MicrosoftOAuthScopeProfile,
  ): MicrosoftReconnectPolicy => {
    if (isTeammatesMicrosoftAccount(credential)) return "not_yours";
    if (
      !sharesAccounts ||
      !credential.is_shared ||
      !addedMailPermission(credential, scopeProfile)
    ) {
      return "allowed";
    }
    return canShare ? "confirm" : "personal_first";
  };
}
