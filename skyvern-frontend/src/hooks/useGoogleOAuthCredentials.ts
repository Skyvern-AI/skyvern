import { useEffect } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { getClient } from "@/api/AxiosClient";
import { useCredentialGetter } from "./useCredentialGetter";
import {
  CreateGoogleOAuthAuthorizeRequest,
  GoogleOAuthAuthorizeResponse,
  GoogleOAuthCredential,
  GoogleOAuthCredentialListResponse,
  GoogleOAuthCredentialResponse,
} from "@/api/types";
import { useToast } from "@/components/ui/use-toast";
import { useHasCapability } from "@/store/PageSlots";
import { accountLabel } from "@/util/accountLabel";
import {
  GOOGLE_GMAIL_REQUIRED_SCOPES,
  GOOGLE_GMAIL_SEND_REQUIRED_SCOPES,
  GOOGLE_REQUIRED_SCOPE_RULES,
} from "@/util/googleScopes";

const BROADCAST_CHANNEL_NAME = "skyvern:google-oauth-credentials";

// Shared across all consumers of the hook in a tab so posting from one
// component reaches listeners in other components without opening N channels.
const credentialBroadcastChannel: BroadcastChannel | null =
  typeof BroadcastChannel !== "undefined"
    ? new BroadcastChannel(BROADCAST_CHANNEL_NAME)
    : null;

// The channel can be disposed by the runtime (e.g. an embedded webview tearing
// down its native bridge during auth navigation) before this fires, in which
// case postMessage throws InvalidStateError. Cross-tab invalidation is
// best-effort, so swallow the failure rather than surfacing it.
export function safePostCredentialsInvalidate(
  channel: Pick<BroadcastChannel, "postMessage"> | null,
): void {
  try {
    channel?.postMessage("invalidate");
  } catch (error) {
    if (error instanceof DOMException && error.name === "InvalidStateError") {
      return;
    }
    throw error;
  }
}

export function broadcastGoogleOAuthCredentialsChanged() {
  safePostCredentialsInvalidate(credentialBroadcastChannel);
}

export function normalizeGoogleOAuthScopes(
  scopes: readonly string[] | string | null | undefined,
): readonly string[] | undefined {
  if (Array.isArray(scopes)) {
    return scopes;
  }
  if (typeof scopes === "string") {
    return scopes
      .split(/[\s,]+/)
      .map((scope) => scope.trim())
      .filter(Boolean);
  }
  return undefined;
}

export function getGoogleOAuthCredentialScopesGranted(
  credential: GoogleOAuthCredential,
): readonly string[] {
  return (
    normalizeGoogleOAuthScopes(credential.scopes_granted) ??
    normalizeGoogleOAuthScopes(credential.scopes) ??
    []
  );
}

export function getGoogleOAuthCredentialScopesRequested(
  credential: GoogleOAuthCredential,
): readonly string[] {
  return normalizeGoogleOAuthScopes(credential.scopes_requested) ?? [];
}

// The list response keys each account's action fit and owner flag by credential id; carry them on the credential.
export function credentialsWithActionFit(
  data: GoogleOAuthCredentialListResponse,
): GoogleOAuthCredential[] {
  return data.credentials.map((credential) => ({
    ...credential,
    action_fit: data.action_fit?.[credential.id],
    connected_by_you: data.connected_by_you?.[credential.id],
    shared_by: data.shared_by?.[credential.id],
    gmail_organize_available: data.gmail_organize_available === true,
  }));
}

export function oauthAccountLabel(
  credential: {
    credential_name: string;
    email_address?: string | null;
  },
  appNames: readonly string[],
): string {
  return accountLabel(
    credential.credential_name,
    credential.email_address,
    appNames,
    "Unnamed account",
  );
}

export function isGoogleOAuthCredentialActive(
  credential: GoogleOAuthCredential,
): boolean {
  if (credential.state) {
    return credential.state === "active";
  }
  return credential.valid === true;
}

export function hasGoogleOAuthCredentialScopes(
  credential: GoogleOAuthCredential,
  requiredScopes: readonly string[],
): boolean {
  const grantedScopes = getGoogleOAuthCredentialScopesGranted(credential);
  const granted = new Set(grantedScopes);
  return requiredScopes.every((scope) => {
    const rule = GOOGLE_REQUIRED_SCOPE_RULES.get(scope);
    return rule ? rule(grantedScopes) : granted.has(scope);
  });
}

export function attemptedGoogleOAuthIntegrationScopes(
  credential: GoogleOAuthCredential,
  requiredScopes: readonly string[],
  capabilityScopes: readonly string[] = requiredScopes,
): boolean {
  const requested = getGoogleOAuthCredentialScopesRequested(credential);
  if (requested.length > 0) {
    const requestedSet = new Set(requested);
    return requiredScopes.every((scope) =>
      scope === GOOGLE_GMAIL_REQUIRED_SCOPES[0]
        ? (GOOGLE_REQUIRED_SCOPE_RULES.get(scope)?.(requested) ?? false)
        : requestedSet.has(scope),
    );
  }
  return hasGoogleOAuthCredentialScopes(credential, capabilityScopes);
}

export type GmailCapability = "read" | "send";

export function googleCredentialGmailCapabilities(
  credential: GoogleOAuthCredential,
): Record<GmailCapability, boolean> {
  return {
    read: hasGoogleOAuthCredentialScopes(
      credential,
      GOOGLE_GMAIL_REQUIRED_SCOPES,
    ),
    send: credential.gmail_send_ready === true,
  };
}

// A cancelled send upgrade leaves the send scope requested but not granted;
// that connection still belongs with the Gmail ones.
export function googleCredentialHasGmailCapability(
  credential: GoogleOAuthCredential,
): boolean {
  const scopes = new Set([
    ...getGoogleOAuthCredentialScopesGranted(credential),
    ...getGoogleOAuthCredentialScopesRequested(credential),
  ]);
  return (
    hasGoogleOAuthCredentialScopes(credential, GOOGLE_GMAIL_REQUIRED_SCOPES) ||
    GOOGLE_GMAIL_SEND_REQUIRED_SCOPES.some((scope) => scopes.has(scope))
  );
}

// Falls back to the first credential even when none are active, so a single
// needs-reconnect account is still selected rather than left blank.
export function getDefaultGoogleOAuthCredentialId(
  credentials: GoogleOAuthCredential[],
): string | undefined {
  return (
    credentials.find(isGoogleOAuthCredentialActive)?.id ?? credentials[0]?.id
  );
}

type ApiError = { response?: { data?: { detail?: string } } } & Error;

export function extractApiErrorMessage(
  error: unknown,
  fallback: string,
): string {
  const err = error as ApiError | undefined;
  return err?.response?.data?.detail || err?.message || fallback;
}

export function googleAccountConnectedToast(shared = false) {
  return shared
    ? {
        title: "Google account connected",
        description:
          "Any run in your organization can use it. To change that, go to Integrations.",
      }
    : {
        title: "Success",
        description: "Google account connected successfully",
      };
}

export function useGoogleOAuthCredentials({
  enabled = true,
  includeEmail = false,
  refetchOnMount,
}: {
  enabled?: boolean;
  includeEmail?: boolean;
  refetchOnMount?: boolean | "always";
} = {}) {
  const credentialGetter = useCredentialGetter();
  const queryClient = useQueryClient();
  const { toast } = useToast();
  const canAuthorize = useHasCapability("google_oauth.authorize");
  const canCallback = useHasCapability("google_oauth.callback");
  const canUpdate = useHasCapability("google_oauth.update");
  const canDelete = useHasCapability("google_oauth.delete");

  useEffect(() => {
    if (!credentialBroadcastChannel) return;
    const listener = () => {
      queryClient.invalidateQueries({ queryKey: ["googleOAuthCredentials"] });
    };
    credentialBroadcastChannel.addEventListener("message", listener);
    return () => {
      credentialBroadcastChannel.removeEventListener("message", listener);
    };
  }, [queryClient]);

  const {
    data: credentials,
    isLoading,
    isFetching,
    isSuccess,
    error,
    refetch: refetchCredentials,
  } = useQuery<GoogleOAuthCredential[]>({
    queryKey: includeEmail
      ? ["googleOAuthCredentials", "includeEmail"]
      : ["googleOAuthCredentials"],
    enabled,
    queryFn: async () => {
      const client = await getClient(credentialGetter);
      const response = await client.get(
        includeEmail
          ? "/google/oauth/credentials?include_email=true"
          : "/google/oauth/credentials",
      );
      return credentialsWithActionFit(
        response.data as GoogleOAuthCredentialListResponse,
      );
    },
    // Moderate staleness so multiple GoogleOAuthCredentialSelector instances
    // (one per Google Sheets block in a workflow) don't all refetch on every
    // window focus. The integrations directory and the OAuth callback path
    // explicitly invalidate this query, so user-visible updates remain prompt.
    staleTime: 30_000,
    refetchOnMount,
    refetchOnWindowFocus: true,
  });

  const authorizeMutation = useMutation({
    mutationFn: async (data: CreateGoogleOAuthAuthorizeRequest) => {
      if (!canAuthorize) {
        throw new Error(
          "Organization admin access is required for this action.",
        );
      }
      const client = await getClient(credentialGetter);
      return await client
        .post("/google/oauth/authorize", data)
        .then((response) => response.data as GoogleOAuthAuthorizeResponse);
    },
    onError: (error: unknown) => {
      toast({
        title: "Error",
        description: extractApiErrorMessage(
          error,
          "Failed to start Google OAuth flow",
        ),
        variant: "destructive",
      });
    },
  });

  const oauthCallbackMutation = useMutation({
    mutationFn: async (data: { code: string; state: string }) => {
      if (!canCallback) {
        throw new Error(
          "Organization admin access is required for this action.",
        );
      }
      const client = await getClient(credentialGetter);
      return await client
        .post("/google/oauth/callback", data)
        .then((response) => response.data as GoogleOAuthCredentialResponse);
    },
    onSuccess: (response) => {
      queryClient.invalidateQueries({
        queryKey: ["googleOAuthCredentials"],
      });
      broadcastGoogleOAuthCredentialsChanged();
      toast(googleAccountConnectedToast(response.credential.is_shared));
    },
    onError: (error: unknown) => {
      toast({
        title: "Error",
        description: extractApiErrorMessage(
          error,
          "Failed to connect Google account",
        ),
        variant: "destructive",
      });
    },
  });

  const renameCredentialMutation = useMutation({
    mutationFn: async (input: {
      credentialId: string;
      credentialName: string;
    }) => {
      if (!canUpdate) {
        throw new Error(
          "Organization admin access is required for this action.",
        );
      }
      const client = await getClient(credentialGetter);
      return await client
        .patch(`/google/oauth/credentials/${input.credentialId}`, {
          credential_name: input.credentialName,
        })
        .then((response) => response.data as GoogleOAuthCredentialResponse);
    },
    onSuccess: () => {
      queryClient.invalidateQueries({
        queryKey: ["googleOAuthCredentials"],
      });
      broadcastGoogleOAuthCredentialsChanged();
      toast({
        title: "Success",
        description: "Connection renamed",
      });
    },
    onError: (error: unknown) => {
      toast({
        title: "Error",
        description: extractApiErrorMessage(
          error,
          "Failed to rename credential",
        ),
        variant: "destructive",
      });
    },
  });

  const makePersonalMutation = useMutation({
    mutationFn: async (credentialId: string) => {
      const client = await getClient(credentialGetter);
      return await client.post(
        `/google/oauth/credentials/${credentialId}/make-personal`,
      );
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["googleOAuthCredentials"] });
      broadcastGoogleOAuthCredentialsChanged();
      toast({ title: "Account is personal" });
    },
    onError: (error: unknown) => {
      toast({
        title: "Error",
        description: extractApiErrorMessage(
          error,
          "Failed to make account personal",
        ),
        variant: "destructive",
      });
    },
  });

  const shareMutation = useMutation({
    mutationFn: async (credentialId: string) => {
      const client = await getClient(credentialGetter);
      return await client.post(
        `/google/oauth/credentials/${credentialId}/share`,
      );
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["googleOAuthCredentials"] });
      broadcastGoogleOAuthCredentialsChanged();
      toast({ title: "Account shared with organization" });
    },
    onError: (error: unknown) => {
      toast({
        title: "Error",
        description: extractApiErrorMessage(error, "Failed to share account"),
        variant: "destructive",
      });
    },
  });

  const deleteCredentialMutation = useMutation({
    mutationFn: async (credentialId: string) => {
      if (!canDelete) {
        throw new Error(
          "Organization admin access is required for this action.",
        );
      }
      const client = await getClient(credentialGetter);
      return await client.delete(`/google/oauth/credentials/${credentialId}`);
    },
    onSuccess: () => {
      queryClient.invalidateQueries({
        queryKey: ["googleOAuthCredentials"],
      });
      broadcastGoogleOAuthCredentialsChanged();
      toast({
        title: "Success",
        description: "Google credential disconnected",
      });
    },
    onError: (error: unknown) => {
      toast({
        title: "Error",
        description: extractApiErrorMessage(
          error,
          "Failed to disconnect credential",
        ),
        variant: "destructive",
      });
    },
  });

  return {
    credentials: credentials ?? [],
    isLoading,
    isFetching,
    isSuccess,
    error,
    refetchCredentials,
    startAuthorize: authorizeMutation.mutateAsync,
    isStartingAuthorize: authorizeMutation.isPending,
    submitOAuthCallback: oauthCallbackMutation.mutate,
    submitOAuthCallbackAsync: oauthCallbackMutation.mutateAsync,
    isSubmittingCallback: oauthCallbackMutation.isPending,
    deleteCredential: deleteCredentialMutation.mutate,
    deleteCredentialAsync: deleteCredentialMutation.mutateAsync,
    isDeletingCredential: deleteCredentialMutation.isPending,
    renameCredentialAsync: renameCredentialMutation.mutateAsync,
    isRenamingCredential: renameCredentialMutation.isPending,
    makePersonalAsync: makePersonalMutation.mutateAsync,
    isMakingPersonal: makePersonalMutation.isPending,
    shareAsync: shareMutation.mutateAsync,
    isSharing: shareMutation.isPending,
  };
}
