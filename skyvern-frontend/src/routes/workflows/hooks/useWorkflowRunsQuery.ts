import { getClient } from "@/api/AxiosClient";
import { WorkflowRunApiResponse } from "@/api/types";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { useQuery } from "@tanstack/react-query";
import { useGlobalWorkflowsQuery } from "./useGlobalWorkflowsQuery";
import {
  buildWorkflowRunsListParams,
  WorkflowRunsListFilters,
} from "./workflowRunsListParams";
import {
  getActiveOrgQueryKeyScope,
  getOrgScopedQueryKey,
  useActiveOrgId,
} from "@/store/ActiveOrgContext";

type QueryReturnType = Array<WorkflowRunApiResponse>;
type UseQueryOptions = Omit<
  Parameters<typeof useQuery<QueryReturnType>>[0],
  "queryKey" | "queryFn" | "enabled"
>;

type Props = {
  workflowPermanentId?: string;
  page: number;
  pageSize?: number;
  // ANDed with the internal gating (workflow id + globalWorkflows loaded).
  enabled?: boolean;
} & WorkflowRunsListFilters &
  UseQueryOptions;

function useWorkflowRunsQuery({
  workflowPermanentId,
  statusFilters,
  page,
  pageSize,
  search,
  enabled,
  createdAtStart,
  createdAtEnd,
  tags,
  includeEmberRuns,
  runIds,
  ...queryOptions
}: Props) {
  const { data: globalWorkflows } = useGlobalWorkflowsQuery();
  const credentialGetter = useCredentialGetter();
  const activeOrgId = useActiveOrgId();
  const activeOrgQueryKeyScope = getActiveOrgQueryKeyScope(activeOrgId);

  return useQuery<Array<WorkflowRunApiResponse>>({
    queryKey: getOrgScopedQueryKey(
      [
        "workflowRuns",
        { statusFilters, tags, includeEmberRuns, runIds },
        workflowPermanentId,
        page,
        pageSize,
        search,
        createdAtStart,
        createdAtEnd,
      ],
      activeOrgQueryKeyScope,
    ),
    queryFn: async ({ signal }) => {
      // The default legacy route supports ?tags= and keeps child workflow
      // runs visible; the /v1 route excludes them, so don't switch on filter.
      const client = await getClient(credentialGetter);
      const isGlobalWorkflow =
        globalWorkflows?.some(
          (workflow) => workflow.workflow_permanent_id === workflowPermanentId,
        ) ?? false;
      const params = buildWorkflowRunsListParams(
        page,
        pageSize,
        isGlobalWorkflow,
        {
          statusFilters,
          search,
          createdAtStart,
          createdAtEnd,
          tags,
          includeEmberRuns,
          runIds,
        },
      );

      return client
        .get(`/workflows/${workflowPermanentId}/runs`, {
          params,
          signal,
        })
        .then((response) => response.data);
    },
    enabled: !!workflowPermanentId && !!globalWorkflows && (enabled ?? true),
    ...queryOptions,
  });
}

export { useWorkflowRunsQuery };
