import type {
  GoogleOAuthCredential,
  MicrosoftOAuthCredential,
} from "@/api/types";

// Only the person who connected an account may reconnect it, or anyone while a shared one has no recorded owner.
export function isTeammatesAccount(
  credential: GoogleOAuthCredential | MicrosoftOAuthCredential,
): boolean {
  return credential.connected_by_you === false && Boolean(credential.shared_by);
}
