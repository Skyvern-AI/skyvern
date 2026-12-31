import type { GoogleOAuthCredential } from "@/api/types";
import { useGoogleOAuthCredentials } from "@/hooks/useGoogleOAuthCredentials";
import { usePageSlots } from "@/store/PageSlots";

export type Sharing = "organization" | "only-you";

export function sharingWords(sharing: Sharing, organization: string) {
  return sharing === "organization"
    ? `Everyone in ${organization}`
    : "Only you";
}

const noOrganization = () => null;

export function useAccountOrganization() {
  const { permissions, useOrganizationName } = usePageSlots();
  const useName = useOrganizationName ?? noOrganization;
  return {
    // Until the permissions are here, a personal workspace looks like an organization.
    visible: Boolean(useOrganizationName) && permissions?.status !== "loading",
    organizationName: useName() || "your organization",
    personal:
      permissions?.status === "unavailable" &&
      permissions.personalWorkspaceOwner === true,
  };
}

export function useSharingLabel(credential: GoogleOAuthCredential) {
  const org = useAccountOrganization();
  const sharing: Sharing =
    !org.personal && credential.is_shared ? "organization" : "only-you";
  return { ...org, sharing };
}

export function useAccountSharing(credential: GoogleOAuthCredential) {
  const label = useSharingLabel(credential);
  const { setSharingAsync, savingSharingIds } = useGoogleOAuthCredentials({
    enabled: false,
  });
  return {
    ...label,
    canChange:
      !label.personal &&
      Boolean(credential.can_share || credential.can_make_personal),
    isSaving: savingSharingIds.includes(credential.id),
    setSharing: (next: Sharing) => {
      if (next === label.sharing) return;
      void setSharingAsync({
        credentialId: credential.id,
        shared: next === "organization",
      }).catch(() => undefined);
    },
  };
}
