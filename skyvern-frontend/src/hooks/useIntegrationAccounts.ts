import { useQuery } from "@tanstack/react-query";
import { getClient } from "@/api/AxiosClient";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { INTEGRATION_ACCOUNTS_QUERY_KEY } from "@/hooks/useOAuthConnections";
import {
  getActiveOrgQueryKeyScope,
  getOrgScopedQueryKey,
  useActiveOrgId,
} from "@/store/ActiveOrgContext";

export type IntegrationState =
  | "connected"
  | "needs_attention"
  | "setup_incomplete"
  | "available"
  | "unavailable"
  | "unknown";

export type IntegrationAccountsStatus = {
  id: string;
  state: IntegrationState;
  connectVia: "broker" | "native" | null;
  accounts: Array<{ state: string }>;
};

export { INTEGRATION_ACCOUNTS_QUERY_KEY };

// One status per app from GET /integrations/accounts, so every provider is placed by the same server rule.
export function useIntegrationAccounts({ enabled = true } = {}) {
  const credentialGetter = useCredentialGetter();
  const activeOrgId = useActiveOrgId();
  return useQuery({
    queryKey: getOrgScopedQueryKey(
      INTEGRATION_ACCOUNTS_QUERY_KEY,
      getActiveOrgQueryKeyScope(activeOrgId),
    ),
    enabled,
    queryFn: async () => {
      const client = await getClient(credentialGetter, "sans-api-v1");
      const response = await client.get<IntegrationAccountsStatus[]>(
        "/integrations/accounts",
      );
      return response.data;
    },
  });
}

export const needsAttention = (state: IntegrationState | undefined) =>
  state === "needs_attention" || state === "setup_incomplete";

export const usableAccountCount = (status: IntegrationAccountsStatus) =>
  status.accounts.filter((account) => account.state === "active").length;
