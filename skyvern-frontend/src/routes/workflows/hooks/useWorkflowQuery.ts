import { getClient } from "@/api/AxiosClient";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { useQuery } from "@tanstack/react-query";
import { WorkflowApiResponse } from "../types/workflowTypes";
import { useGlobalWorkflowsQuery } from "./useGlobalWorkflowsQuery";

type Props = {
  workflowPermanentId?: string;
  staleTime?: number;
};

function useWorkflowQuery({ workflowPermanentId, staleTime }: Props) {
  const {
    data: globalWorkflows,
    isUnavailable: isListUnavailable,
    newerThan: listNewerThan,
  } = useGlobalWorkflowsQuery();
  const credentialGetter = useCredentialGetter();

  return useQuery<WorkflowApiResponse>({
    queryKey: ["workflow", workflowPermanentId],
    queryFn: async () => {
      const lookUp = async (
        list: typeof globalWorkflows,
      ): Promise<WorkflowApiResponse> => {
        const client = await getClient(credentialGetter);
        const isGlobalWorkflow = list?.some(
          (workflow) => workflow.workflow_permanent_id === workflowPermanentId,
        );
        const params = new URLSearchParams();
        if (isGlobalWorkflow) {
          params.set("template", "true");
        }
        try {
          const response = await client.get(
            `/workflows/${workflowPermanentId}`,
            { params },
          );
          return response.data;
        } catch (error) {
          // A ready-made agent is only found with the list. By now the list may be there, or on its way.
          const newer = isListUnavailable && (await listNewerThan(list));
          if (!newer) throw error;
          return lookUp(newer);
        }
      };
      return lookUp(globalWorkflows);
    },
    enabled: !!globalWorkflows && !!workflowPermanentId,
    ...(staleTime === undefined ? {} : { staleTime }),
    // Keep showing stale data during refetch to prevent flash of empty content
    placeholderData: (previousData) => previousData,
  });
}

export { useWorkflowQuery };
