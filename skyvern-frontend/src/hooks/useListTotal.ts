import { getClient } from "@/api/AxiosClient";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import {
  getActiveOrgQueryKeyScope,
  getOrgScopedQueryKey,
  useActiveOrgId,
} from "@/store/ActiveOrgContext";
import { useQuery } from "@tanstack/react-query";

type ListTotal = { value: number; capped: boolean };

type ApiVersion = Parameters<typeof getClient>[1];

type Props = {
  // The list's own key prefix, so invalidating the list also refreshes its total.
  queryKeyPrefix: string;
  path: string;
  apiVersion?: ApiVersion;
  // The list's request params; page and page_size are replaced.
  params: URLSearchParams;
  enabled?: boolean;
  refetchOnMount?: boolean | "always";
};

function readListTotal(headers: Record<string, unknown>): ListTotal | null {
  const raw = headers["x-total-count"];
  if (typeof raw !== "string" || !/^\d+$/.test(raw.trim())) {
    return null;
  }
  const value = Number(raw.trim());
  if (!Number.isSafeInteger(value)) {
    return null;
  }
  return {
    value,
    capped: headers["x-total-count-capped"] === "true",
  };
}

function useListTotal({
  queryKeyPrefix,
  path,
  apiVersion = "v1",
  params,
  enabled = true,
  refetchOnMount,
}: Props) {
  const credentialGetter = useCredentialGetter();
  const activeOrgId = useActiveOrgId();
  const filterParams = new URLSearchParams(params);
  filterParams.delete("page");
  filterParams.delete("page_size");
  const filterKey = filterParams.toString();

  const query = useQuery<ListTotal | null>({
    queryKey: getOrgScopedQueryKey(
      [queryKeyPrefix, "total", path, apiVersion, filterKey],
      getActiveOrgQueryKeyScope(activeOrgId),
    ),
    queryFn: async ({ signal }) => {
      const client = await getClient(credentialGetter, apiVersion);
      const requestParams = new URLSearchParams(filterKey);
      requestParams.set("page", "1");
      requestParams.set("page_size", "1");
      requestParams.set("include_total", "true");
      const response = await client.get(path, {
        params: requestParams,
        signal,
      });
      return readListTotal(response.headers ?? {});
    },
    enabled,
    refetchOnMount,
  });

  return {
    total: query.data ?? undefined,
    refetch: query.refetch,
  };
}

export { useListTotal };
export type { ListTotal };
