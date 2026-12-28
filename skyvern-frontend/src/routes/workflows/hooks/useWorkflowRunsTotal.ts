import { useListTotal } from "@/hooks/useListTotal";
import { useGlobalWorkflowsQuery } from "./useGlobalWorkflowsQuery";
import {
  buildWorkflowRunsListParams,
  WorkflowRunsListFilters,
} from "./workflowRunsListParams";

type Props = WorkflowRunsListFilters & {
  workflowPermanentId?: string;
  enabled?: boolean;
  refetchOnMount?: boolean | "always";
};

function useWorkflowRunsTotal({
  workflowPermanentId,
  enabled,
  refetchOnMount,
  ...filters
}: Props) {
  const { data: globalWorkflows } = useGlobalWorkflowsQuery();
  const isGlobalWorkflow =
    globalWorkflows?.some(
      (workflow) => workflow.workflow_permanent_id === workflowPermanentId,
    ) ?? false;
  return useListTotal({
    queryKeyPrefix: "workflowRuns",
    path: `/workflows/${workflowPermanentId}/runs`,
    params: buildWorkflowRunsListParams(1, 1, isGlobalWorkflow, filters),
    enabled: !!workflowPermanentId && !!globalWorkflows && (enabled ?? true),
    refetchOnMount,
  });
}

export { useWorkflowRunsTotal };
