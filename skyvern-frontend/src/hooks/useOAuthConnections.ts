import {
  type QueryClient,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { getClient, type CredentialGetter } from "@/api/AxiosClient";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import {
  getActiveOrgQueryKeyScope,
  getOrgScopedQueryKey,
  useActiveOrgId,
} from "@/store/ActiveOrgContext";

// An account connected through a shared-route OAuth provider.
export type OAuthConnection = {
  id: string;
  provider: string;
  credential_name: string;
  email_address: string | null;
  display_name: string | null;
  state: "active" | "error" | string;
  scopes_granted: string[];
  shared_with_organization: boolean;
  connected_by_you: boolean;
  can_manage: boolean;
  created_at: string;
  modified_at: string;
};

export const OAUTH_CONNECTIONS_QUERY_KEY = ["oauthConnections"] as const;
// The directory's per-app status query key, kept here so both pickers invalidate the same query.
export const INTEGRATION_ACCOUNTS_QUERY_KEY = ["integrationAccounts"] as const;

function invalidateConnectionQueries(queryClient: QueryClient) {
  return Promise.all([
    queryClient.invalidateQueries({ queryKey: OAUTH_CONNECTIONS_QUERY_KEY }),
    queryClient.invalidateQueries({ queryKey: INTEGRATION_ACCOUNTS_QUERY_KEY }),
  ]);
}
export const OAUTH_CONNECTION_REDIRECT_PATH = (provider: string) =>
  `/integrations/oauth/${encodeURIComponent(provider)}/callback`;

// Google and Microsoft accounts have their own credential stores; every other provider uses the shared connections.
export function isConnectionProvider(
  provider: string | undefined,
): provider is string {
  return (
    provider !== undefined && provider !== "google" && provider !== "microsoft"
  );
}

export function isOAuthConnectionActive(connection: OAuthConnection): boolean {
  return connection.state === "active";
}

export function oauthConnectionLabel(connection: OAuthConnection): string {
  const detail = connection.email_address ?? connection.display_name;
  return detail && detail !== connection.credential_name
    ? `${connection.credential_name} (${detail})`
    : connection.credential_name;
}

function path(provider: string, rest = ""): string {
  return `/integrations/oauth/${encodeURIComponent(provider)}${rest}`;
}

export async function startOAuthConnectionAuthorize(
  credentialGetter: CredentialGetter | null,
  provider: string,
  credentialName: string,
): Promise<{ authorize_url: string; state: string }> {
  const client = await getClient(credentialGetter);
  const response = await client.post<{ authorize_url: string; state: string }>(
    path(provider, "/authorize"),
    {
      redirect_uri: `${window.location.origin}${OAUTH_CONNECTION_REDIRECT_PATH(provider)}`,
      credential_name: credentialName,
    },
  );
  return response.data;
}

export function useOAuthConnections(
  provider: string | undefined,
  enabled = true,
) {
  const credentialGetter = useCredentialGetter();
  const activeOrgId = useActiveOrgId();
  const queryClient = useQueryClient();
  const queryKey = getOrgScopedQueryKey(
    [...OAUTH_CONNECTIONS_QUERY_KEY, provider ?? ""],
    getActiveOrgQueryKeyScope(activeOrgId),
  );
  const query = useQuery({
    queryKey,
    enabled: enabled && Boolean(provider),
    queryFn: async () => {
      const client = await getClient(credentialGetter);
      const response = await client.get<{
        connections: OAuthConnection[];
        can_connect?: boolean;
      }>(path(provider!, "/connections"));
      return response.data;
    },
    staleTime: 30_000,
    refetchOnWindowFocus: true,
  });
  const invalidate = () => invalidateConnectionQueries(queryClient);

  const authorize = useMutation({
    mutationFn: (credentialName: string) =>
      startOAuthConnectionAuthorize(
        credentialGetter,
        provider!,
        credentialName,
      ),
  });
  const disconnect = useMutation({
    mutationFn: async (connectionId: string) => {
      const client = await getClient(credentialGetter);
      await client.delete(
        path(provider!, `/connections/${encodeURIComponent(connectionId)}`),
      );
    },
    onSettled: invalidate,
  });
  const setShared = useMutation({
    mutationFn: async ({
      connectionId,
      shared,
    }: {
      connectionId: string;
      shared: boolean;
    }) => {
      const client = await getClient(credentialGetter);
      const url = path(
        provider!,
        `/connections/${encodeURIComponent(connectionId)}/share`,
      );
      await (shared ? client.post(url) : client.delete(url));
    },
    onSettled: invalidate,
  });

  return {
    connections: query.data?.connections ?? [],
    // False until the list loads, and when the app is not switched on for this organization (its existing accounts can still be managed).
    canConnect: query.data?.can_connect === true,
    isLoading: query.isLoading,
    isFetching: query.isFetching,
    error: query.error,
    startAuthorizeAsync: authorize.mutateAsync,
    isRedirecting: authorize.isPending,
    disconnectAsync: disconnect.mutateAsync,
    isDisconnecting: disconnect.isPending,
    setSharedAsync: setShared.mutateAsync,
    isSharing: setShared.isPending,
  };
}

export function useCompleteOAuthConnection() {
  const credentialGetter = useCredentialGetter();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({
      provider,
      state,
      code,
      error,
    }: {
      provider: string;
      state: string;
      code: string | null;
      error: string | null;
    }) => {
      const client = await getClient(credentialGetter);
      const response = await client.post<OAuthConnection>(
        path(provider, "/callback"),
        { state, code, error },
      );
      return response.data;
    },
    onSettled: () => invalidateConnectionQueries(queryClient),
  });
}

export type OAuthConnectionOption = { value: string; label: string };
export type OAuthConnectionOptionList = {
  options: OAuthConnectionOption[];
  truncated: boolean;
};

// Choices for an action field marked format "connection_option", read with the chosen account.
export function useOAuthConnectionOptions(
  provider: string | undefined,
  connectionId: string | undefined,
  kind: string | undefined,
  parent: string | undefined,
  enabled: boolean,
) {
  const credentialGetter = useCredentialGetter();
  return useQuery({
    queryKey: [
      ...OAUTH_CONNECTIONS_QUERY_KEY,
      "options",
      provider,
      connectionId,
      kind,
      parent ?? "",
    ],
    enabled: enabled && Boolean(provider && connectionId && kind),
    queryFn: async () => {
      const client = await getClient(credentialGetter);
      const params = parent ? `?parent=${encodeURIComponent(parent)}` : "";
      const response = await client.get<OAuthConnectionOptionList>(
        path(
          provider!,
          `/connections/${encodeURIComponent(connectionId!)}/options/${encodeURIComponent(kind!)}${params}`,
        ),
      );
      return {
        options: response.data.options,
        truncated: Boolean(response.data.truncated),
      };
    },
    staleTime: 60_000,
    retry: false,
  });
}
