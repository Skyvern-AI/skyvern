import { isAxiosError } from "axios";
import { useMutation, useQueryClient } from "@tanstack/react-query";

import { getClient } from "@/api/AxiosClient";
import { DebugSessionApiResponse } from "@/api/types";
import { toast } from "@/components/ui/use-toast";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { useWorkflowPermanentId } from "@/routes/workflows/WorkflowPermanentIdContext";
import { adoptDebugSession } from "@/routes/workflows/hooks/useDebugSessionQuery";

// Replaces the editor's browser with a fresh one on a desktop machine, or on Skyvern cloud for null.
export function useSwitchDebugBrowser() {
  const workflowPermanentId = useWorkflowPermanentId();
  const credentialGetter = useCredentialGetter();
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: ["switchDebugBrowser"],
    mutationFn: async (machineId: string | null) => {
      const client = await getClient(credentialGetter, "sans-api-v1");
      return client.post<DebugSessionApiResponse>(
        `/debug-session/${workflowPermanentId}/new`,
        undefined,
        machineId ? { params: { desktop_machine_id: machineId } } : undefined,
      );
    },
    onSuccess: (response) => {
      adoptDebugSession(queryClient, workflowPermanentId, response.data);
    },
    onError: (error) => {
      // The server may have closed the old browser before refusing, so read back what is current.
      void queryClient.invalidateQueries({
        queryKey: ["debugSession", workflowPermanentId],
      });
      const detail =
        isAxiosError(error) && typeof error.response?.data?.detail === "string"
          ? error.response.data.detail
          : undefined;
      toast({
        variant: "destructive",
        title: "Couldn't move the browser",
        description: detail,
      });
    },
  });
}
