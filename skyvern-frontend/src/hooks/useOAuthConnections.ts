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
  kind: "sign_in" | "key" | "none";
  credential_name: string;
  email_address: string | null;
  display_name: string | null;
  state: "active" | "error" | string;
  asks_for_sign_in?: boolean;
  scopes_granted: string[];
  shared_with_organization: boolean;
  connected_by_you: boolean;
  can_manage: boolean;
  created_at: string;
  modified_at: string;
  note?: string | null;
};

// A field of an app's key form; the server never returns a saved value.
export type OAuthKeyField = {
  key: string;
  label: string;
  secret: boolean;
  help: string | null;
};

export const OAUTH_CONNECTIONS_QUERY_KEY = ["oauthConnections"] as const;
// The directory's per-app status query key, kept here so both pickers invalidate the same query.
export const INTEGRATION_ACCOUNTS_QUERY_KEY = ["integrationAccounts"] as const;

export function invalidateConnectionQueries(queryClient: QueryClient) {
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

export function oauthConnectionSharingLabel(
  connection: OAuthConnection,
): string {
  if (connection.shared_with_organization) return "Shared with organization";
  return connection.connected_by_you ? "Personal" : "Personal to its connector";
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

export function oauthConnectionsQueryKey(
  provider: string | undefined,
  activeOrgId: string | undefined,
) {
  return getOrgScopedQueryKey(
    [...OAUTH_CONNECTIONS_QUERY_KEY, provider ?? ""],
    getActiveOrgQueryKeyScope(activeOrgId),
  );
}

export function useOAuthConnections(
  provider: string | undefined,
  enabled = true,
) {
  const credentialGetter = useCredentialGetter();
  const activeOrgId = useActiveOrgId();
  const queryClient = useQueryClient();
  const query = useQuery({
    queryKey: oauthConnectionsQueryKey(provider, activeOrgId),
    enabled: enabled && Boolean(provider),
    queryFn: async () => {
      const client = await getClient(credentialGetter);
      const response = await client.get<{
        connections: OAuthConnection[];
        can_connect?: boolean;
        sign_in?: boolean;
        key_fields?: OAuthKeyField[] | null;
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
  const saveKey = useMutation({
    mutationFn: async ({
      credentialName,
      fields,
    }: {
      credentialName: string;
      fields: Record<string, string>;
    }) => {
      const client = await getClient(credentialGetter);
      const response = await client.post<OAuthConnection>(
        path(provider!, "/connections"),
        { credential_name: credentialName, fields },
      );
      return response.data;
    },
    gcTime: 0,
    onSettled: invalidate,
  });
  const replaceKey = useMutation({
    mutationFn: async ({
      connectionId,
      fields,
    }: {
      connectionId: string;
      fields: Record<string, string>;
    }) => {
      const client = await getClient(credentialGetter);
      const response = await client.put<OAuthConnection>(
        path(provider!, `/connections/${encodeURIComponent(connectionId)}/key`),
        { fields },
      );
      return response.data;
    },
    gcTime: 0,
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
    signIn: query.data?.sign_in ?? true,
    keyFields: query.data?.key_fields ?? null,
    isLoading: query.isLoading,
    isFetching: query.isFetching,
    error: query.error,
    startAuthorizeAsync: authorize.mutateAsync,
    isRedirecting: authorize.isPending,
    disconnectAsync: disconnect.mutateAsync,
    isDisconnecting: disconnect.isPending,
    // Reset once settled, with gcTime 0, so the key values in the mutation's variables are dropped from memory.
    saveKeyAsync: (body: Parameters<typeof saveKey.mutateAsync>[0]) =>
      saveKey.mutateAsync(body).finally(saveKey.reset),
    replaceKeyAsync: (body: Parameters<typeof replaceKey.mutateAsync>[0]) =>
      replaceKey.mutateAsync(body).finally(replaceKey.reset),
    isSavingKey: saveKey.isPending || replaceKey.isPending,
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
      iss,
    }: {
      provider: string;
      state: string;
      code: string | null;
      error: string | null;
      iss?: string | null;
    }) => {
      const client = await getClient(credentialGetter);
      const response = await client.post<OAuthConnection>(
        path(provider, "/callback"),
        { state, code, error, ...(iss != null ? { iss } : {}) },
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
