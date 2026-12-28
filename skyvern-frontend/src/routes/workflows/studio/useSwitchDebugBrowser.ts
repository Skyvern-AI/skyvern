import { isAxiosError } from "axios";
import {
  type QueryClient,
  useMutation,
  useQueryClient,
} from "@tanstack/react-query";

import { type CredentialGetter, getClient } from "@/api/AxiosClient";
import { DebugSessionApiResponse } from "@/api/types";
import { toast } from "@/components/ui/use-toast";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { useWorkflowPermanentId } from "@/routes/workflows/WorkflowPermanentIdContext";
import { adoptDebugSession } from "@/routes/workflows/hooks/useDebugSessionQuery";

// Replaces the editor's browser and adopts the new session, or reads back what is current when refused.
export async function moveDebugBrowser(
  credentialGetter: CredentialGetter | null,
  queryClient: QueryClient,
  workflowPermanentId: string | undefined,
  machineId: string | null,
): Promise<DebugSessionApiResponse> {
  const client = await getClient(credentialGetter, "sans-api-v1");
  try {
    const response = await client.post<DebugSessionApiResponse>(
      `/debug-session/${workflowPermanentId}/new`,
      undefined,
      machineId ? { params: { desktop_machine_id: machineId } } : undefined,
    );
    adoptDebugSession(queryClient, workflowPermanentId, response.data);
    return response.data;
  } catch (error) {
    void queryClient.invalidateQueries({
      queryKey: ["debugSession", workflowPermanentId],
    });
    throw error;
  }
}

// Replaces the editor's browser with a fresh one on a desktop machine, or on Skyvern cloud for null.
export function useSwitchDebugBrowser() {
  const workflowPermanentId = useWorkflowPermanentId();
  const credentialGetter = useCredentialGetter();
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: ["switchDebugBrowser"],
    mutationFn: (machineId: string | null) =>
      moveDebugBrowser(
        credentialGetter,
        queryClient,
        workflowPermanentId,
        machineId,
      ),
    onError: (error) => {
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
