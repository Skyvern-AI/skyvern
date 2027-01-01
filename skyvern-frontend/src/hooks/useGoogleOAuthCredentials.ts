import { useEffect } from "react";
import {
  type QueryClient,
  useMutation,
  useMutationState,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { getClient } from "@/api/AxiosClient";
import { useConnectedAccountStore } from "@/components/google-account/connectedAccountStore";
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
  message: "invalidate" | SharedAccount = "invalidate",
): void {
  try {
    channel?.postMessage(message);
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

type SharingChange = { credentialId: string; shared: boolean };
type SharedAccount = { sharedId: string };
const SHARING_MUTATION_KEY = ["googleOAuthCredentialSharing"];
const ALL_LISTS = { queryKey: ["googleOAuthCredentials"] };
// A page that is still here so long after the server's answer did not leave for Google.
const PAGE_LEAVES_MS = 30_000;
const countLeaving = (change: 1 | -1) =>
  useConnectedAccountStore.setState(({ leaving }) => ({
    leaving: leaving + change,
  }));

// A shared account is written into the loaded lists at once, so that no tab calls it personal, even when the reload
// fails. That it is personal, and what the person may do next, comes only from a loaded list, because the answer to an
// older choice can come last.
async function reloadLists(queryClient: QueryClient, sharedId?: string) {
  // The reload below replaces a load that runs only for a list that is on the screen and already has data.
  await queryClient.cancelQueries({
    ...ALL_LISTS,
    predicate: (query) => !query.isActive() || query.state.data === undefined,
  });
  if (sharedId) {
    queryClient.setQueriesData<GoogleOAuthCredentialListResponse>(
      ALL_LISTS,
      (list) =>
        list && {
          ...list,
          credentials: list.credentials.map((account) =>
            account.id === sharedId
              ? {
                  ...account,
                  is_shared: true,
                  can_share: false,
                  can_make_personal: false,
                }
              : account,
          ),
        },
    );
  }
  await queryClient.invalidateQueries(ALL_LISTS);
}

// One listener for the tab, which stays: a list that is not on the screen must learn of a change as well.
const listeningClients = new WeakSet<QueryClient>();
function listenForOtherTabs(queryClient: QueryClient) {
  if (!credentialBroadcastChannel || listeningClients.has(queryClient)) return;
  listeningClients.add(queryClient);
  credentialBroadcastChannel.addEventListener("message", ({ data }) => {
    void reloadLists(queryClient, (data as Partial<SharedAccount>).sharedId);
  });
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
): { credentials: GoogleOAuthCredential[]; gmailOrganizeAvailable: boolean } {
  const gmailOrganizeAvailable = data.gmail_organize_available === true;
  const credentials = data.credentials.map((credential) => ({
    ...credential,
    action_fit: data.action_fit?.[credential.id],
    connected_by_you: data.connected_by_you?.[credential.id],
    shared_by: data.shared_by?.[credential.id],
    gmail_organize_available: gmailOrganizeAvailable,
  }));
  return { credentials, gmailOrganizeAvailable };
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

// The server lets only the person who connected a shared account rename it or sign in to it again.
export function isColleaguesGoogleAccount(
  credential: GoogleOAuthCredential,
): boolean {
  return !!credential.shared_by && !credential.connected_by_you;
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

type ApiError = {
  response?: { status?: number; data?: { detail?: unknown } };
} & Error;

export function extractApiErrorMessage(
  error: unknown,
  fallback: string,
): string {
  const err = error as ApiError | undefined;
  // A refusal by role carries an object here, and a validation error a list, which a toast cannot show.
  const detail = err?.response?.data?.detail;
  const message =
    typeof detail === "object" && detail !== null && "message" in detail
      ? detail.message
      : detail;
  return (typeof message === "string" && message) || err?.message || fallback;
}

export const googleReconnectToast = {
  title: "Success",
  description: "Google account connected successfully",
};

export function useGoogleOAuthCredentials({
  enabled = true,
  includeEmail = false,
  refetchOnMount,
  signInWindow = false,
}: {
  enabled?: boolean;
  includeEmail?: boolean;
  refetchOnMount?: boolean | "always";
  signInWindow?: boolean;
} = {}) {
  const credentialGetter = useCredentialGetter();
  const queryClient = useQueryClient();
  const { toast } = useToast();
  const canAuthorize = useHasCapability("google_oauth.authorize");
  const canCallback = useHasCapability("google_oauth.callback");
  const canUpdate = useHasCapability("google_oauth.update");
  const canDelete = useHasCapability("google_oauth.delete");

  useEffect(() => listenForOtherTabs(queryClient), [queryClient]);

  const {
    data: list,
    isLoading,
    isFetching,
    isSuccess,
    error,
    refetch: refetchCredentials,
  } = useQuery({
    queryKey: includeEmail
      ? ["googleOAuthCredentials", "includeEmail"]
      : ["googleOAuthCredentials"],
    enabled,
    queryFn: async () => {
      const client = await getClient(credentialGetter);
      const response = await client.get<GoogleOAuthCredentialListResponse>(
        includeEmail
          ? "/google/oauth/credentials?include_email=true"
          : "/google/oauth/credentials",
      );
      return response.data;
    },
    select: credentialsWithActionFit,
    // Moderate staleness so multiple GoogleOAuthCredentialSelector instances
    // (one per Google Sheets block in a workflow) don't all refetch on every
    // window focus. The integrations directory and the OAuth callback path
    // explicitly invalidate this query, so user-visible updates remain prompt.
    staleTime: 30_000,
    refetchOnMount,
    refetchOnWindowFocus: true,
  });

  const authorizeMutation = useMutation({
    onMutate: () => {
      const { openId, shownId, close } = useConnectedAccountStore.getState();
      // A visible card saves its name on close, and the sign-in waits for it.
      if (openId === shownId) close();
      if (!signInWindow) countLeaving(1);
    },
    mutationFn: async (data: CreateGoogleOAuthAuthorizeRequest) => {
      if (!canAuthorize) {
        throw new Error(
          "Organization admin access is required for this action.",
        );
      }
      const client = await getClient(credentialGetter);
      const response = await client.post("/google/oauth/authorize", data);
      await useConnectedAccountStore.getState().saving;
      return response.data as GoogleOAuthAuthorizeResponse;
    },
    onSuccess: () => {
      if (!signInWindow) setTimeout(() => countLeaving(-1), PAGE_LEAVES_MS);
    },
    onError: (error: unknown) => {
      if (!signInWindow) countLeaving(-1);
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
    onSuccess: () => {
      void reloadLists(queryClient);
      broadcastGoogleOAuthCredentialsChanged();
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
      silent?: boolean;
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
    onSuccess: (_, input) => {
      void reloadLists(queryClient);
      broadcastGoogleOAuthCredentialsChanged();
      if (!input.silent)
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

  const sharingMutation = useMutation({
    mutationKey: SHARING_MUTATION_KEY,
    mutationFn: async ({ credentialId, shared }: SharingChange) => {
      const client = await getClient(credentialGetter);
      await client.post(
        `/google/oauth/credentials/${credentialId}/${shared ? "share" : "make-personal"}`,
      );
    },
    onError: (error: unknown, { shared }) => {
      toast({
        title: "Error",
        description: extractApiErrorMessage(
          error,
          shared
            ? "Failed to share account"
            : "Failed to make account personal",
        ),
        variant: "destructive",
      });
    },
    // Pending until the reload has brought what the person may do next.
    onSettled: (_, error, { credentialId, shared }) => {
      const status = (error as ApiError | null)?.response?.status ?? 500;
      // Without a clear refusal, the server may have shared the account.
      const sharedId =
        shared && (!error || status >= 500) ? credentialId : undefined;
      safePostCredentialsInvalidate(
        credentialBroadcastChannel,
        sharedId ? { sharedId } : "invalidate",
      );
      return reloadLists(queryClient, sharedId);
    },
  });
  // Every control of an account shares this, so that none takes a choice while another one is saved.
  const savingSharingIds = useMutationState({
    filters: { mutationKey: SHARING_MUTATION_KEY, status: "pending" },
    select: (mutation) =>
      (mutation.state.variables as SharingChange).credentialId,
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
      void reloadLists(queryClient);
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
    credentials: list?.credentials ?? [],
    gmailOrganizeAvailable: list?.gmailOrganizeAvailable,
    isLoading,
    isFetching,
    isSuccess,
    error,
    refetchCredentials,
    invalidateCredentials: () => reloadLists(queryClient),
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
    setSharingAsync: sharingMutation.mutateAsync,
    savingSharingIds,
  };
}
