import { getClient } from "@/api/AxiosClient";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { useQuery } from "@tanstack/react-query";
import { TaskRunListItem } from "@/api/types";
import { buildRunsListParams, RunsListFilters } from "@/hooks/runsListParams";
import {
  getActiveOrgQueryKeyScope,
  getOrgScopedQueryKey,
  useActiveOrgId,
} from "@/store/ActiveOrgContext";

type QueryReturnType = Array<TaskRunListItem>;
type UseQueryOptions = Omit<
  Parameters<typeof useQuery<QueryReturnType>>[0],
  "queryKey" | "queryFn"
>;

type Props = {
  page?: number;
  pageSize?: number;
} & RunsListFilters &
  UseQueryOptions;

function useRunsQuery({
  page = 1,
  pageSize = 10,
  statusFilters,
  runTypeFilters,
  search,
  tags,
  workflowPermanentIds,
  failureCategory,
  excludeEmberRuns,
  ...queryOptions
}: Props) {
  const credentialGetter = useCredentialGetter();
  const activeOrgId = useActiveOrgId();
  const activeOrgQueryKeyScope = getActiveOrgQueryKeyScope(activeOrgId);
  return useQuery<Array<TaskRunListItem>>({
    queryKey: getOrgScopedQueryKey(
      [
        "runs",
        {
          statusFilters,
          runTypeFilters,
          tags,
          workflowPermanentIds,
          failureCategory,
          excludeEmberRuns,
        },
        page,
        pageSize,
        search,
      ],
      activeOrgQueryKeyScope,
    ),
    queryFn: async ({ signal }) => {
      const client = await getClient(credentialGetter, "sans-api-v1");
      const params = buildRunsListParams(page, pageSize, {
        statusFilters,
        runTypeFilters,
        search,
        tags,
        workflowPermanentIds,
        failureCategory,
        excludeEmberRuns,
      });
      return client.get("/runs", { params, signal }).then((res) => res.data);
    },
    ...queryOptions,
  });
}

export { useRunsQuery };
