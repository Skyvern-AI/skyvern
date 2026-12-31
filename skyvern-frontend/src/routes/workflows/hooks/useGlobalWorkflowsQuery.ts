import { getClient } from "@/api/AxiosClient";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { WorkflowApiResponse } from "../types/workflowTypes";

const queryKey = ["globalWorkflows"];
const NO_TEMPLATES: Array<WorkflowApiResponse> = [];

function useGlobalWorkflowsQuery() {
  const credentialGetter = useCredentialGetter();
  const queryClient = useQueryClient();
  const { data, isLoading, isFetched, refetch } = useQuery({
    queryKey,
    queryFn: async () => {
      const client = await getClient(credentialGetter);
      const params = new URLSearchParams();
      params.set("template", "true");
      params.set("page_size", "100");
      return client
        .get<Array<WorkflowApiResponse>>("/workflows", {
          params,
        })
        .then((response) => response.data);
    },
  });
  // A person's own agents don't need this list. Once it has failed to load, their pages go on
  // without it, also while it is being asked for again.
  const isUnavailable = data === undefined && isFetched;
  return {
    data: isUnavailable ? NO_TEMPLATES : data,
    isLoading,
    isUnavailable,
    /** The list if it's another one by now, or what the request that's on its way brings: none if it fails, too. */
    newerThan: async (known: Array<WorkflowApiResponse> | undefined) => {
      if (queryClient.isFetching({ queryKey })) {
        const answer = await refetch({ cancelRefetch: false });
        return answer.data ?? NO_TEMPLATES;
      }
      const list =
        queryClient.getQueryData<Array<WorkflowApiResponse>>(queryKey);
      return list === known ? undefined : list;
    },
  };
}

export { useGlobalWorkflowsQuery };
