import { getClient } from "@/api/AxiosClient";
import { toast } from "@/components/ui/use-toast";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { withRedactedExamples } from "@/routes/discover/templateCatalog";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { AxiosError } from "axios";
import { useNodeCollapseStore } from "../editor/collapse/useNodeCollapseStore";
import { convert } from "../editor/workflowEditorUtils";
import { toBackendYaml } from "@/util/backendYaml";
import { useCreateWorkflowMutation } from "./useCreateWorkflowMutation";
import { WorkflowApiResponse } from "../types/workflowTypes";
import { WorkflowCreateYAMLRequest } from "../types/workflowYamlTypes";
import { blankMaskedHeaderValues } from "@/util/secretHeaders";

function downloadFile(fileName: string, contents: string) {
  const element = document.createElement("a");
  element.setAttribute(
    "href",
    "data:text/plain;charset=utf-8," + encodeURIComponent(contents),
  );
  element.setAttribute("download", fileName);

  element.style.display = "none";
  document.body.appendChild(element);

  element.click();

  document.body.removeChild(element);
}

// The API returns hidden header values as ***, so a copy or export keeps the header names with blank values.
function blankMaskedRequestHeaders(request: WorkflowCreateYAMLRequest) {
  const extra = blankMaskedHeaderValues(request.extra_http_headers);
  const cdp = blankMaskedHeaderValues(request.cdp_connect_headers);
  return {
    request: {
      ...request,
      extra_http_headers: extra.headers,
      cdp_connect_headers: cdp.headers,
    },
    blankedHeaderNames: [...extra.blankedNames, ...cdp.blankedNames],
  };
}

function convertForDuplicate(workflow: WorkflowApiResponse) {
  return blankMaskedRequestHeaders(
    convert(
      {
        ...withRedactedExamples(workflow),
        title: `Copy of ${workflow.title}`,
      },
      { asNewWorkflow: true },
    ),
  );
}

function convertForExport(workflow: WorkflowApiResponse) {
  return blankMaskedRequestHeaders(convert(workflow));
}

type BlankedHeadersAction = "duplicate" | "export";

function blankedHeadersNote(
  names: Array<string>,
  action: BlankedHeadersAction,
): string | undefined {
  if (names.length === 0) {
    return undefined;
  }
  const list = [...new Set(names)].join(", ");
  if (action === "export") {
    return `Hidden header values are blank in the downloaded file: ${list}. Fill them in after you import it.`;
  }
  return `Hidden header values were not copied: ${list}. Re-enter them in the copy before running.`;
}

function blankedHeadersToast(
  names: Array<string>,
  action: BlankedHeadersAction,
): { title: string; description: string } | undefined {
  const note = blankedHeadersNote(names, action);
  if (!note) {
    return undefined;
  }
  return {
    title:
      action === "export"
        ? "Header values were left blank"
        : "Header values were not copied",
    description: note,
  };
}

function toastBlankedHeaders(
  names: Array<string>,
  action: BlankedHeadersAction,
) {
  const note = blankedHeadersToast(names, action);
  if (note) {
    toast(note);
  }
}

// Single-row mutations shared by WorkflowActions (the workflow page's actions
// dropdown) and the agents-list right-click context menu so they can't drift.
function useWorkflowRowActions(workflow: WorkflowApiResponse) {
  const credentialGetter = useCredentialGetter();
  const queryClient = useQueryClient();
  const createWorkflowMutation = useCreateWorkflowMutation();

  const deleteWorkflowMutation = useMutation({
    mutationFn: async (id: string) => {
      const client = await getClient(credentialGetter);
      return client.delete(`/workflows/${id}`);
    },
    onSuccess: (_data, deletedId) => {
      queryClient.invalidateQueries({
        queryKey: ["workflows"],
      });
      queryClient.invalidateQueries({
        queryKey: ["folders"],
      });
      useNodeCollapseStore.getState().pruneWorkflow(deletedId);
    },
    onError: (error: AxiosError) => {
      toast({
        variant: "destructive",
        title: "Failed to delete agent",
        description: error.message,
      });
    },
  });

  const templateMutation = useMutation({
    mutationFn: async ({
      workflowPermanentId,
      isTemplate,
    }: {
      workflowPermanentId: string;
      isTemplate: boolean;
    }) => {
      // Template endpoint only exists on /v1 (no /api prefix)
      const client = await getClient(credentialGetter, "sans-api-v1");
      return client.put(
        `/workflows/${workflowPermanentId}/template?is_template=${isTemplate}`,
      );
    },
    onSuccess: (_, variables) => {
      queryClient.invalidateQueries({
        queryKey: ["workflows"],
      });
      queryClient.invalidateQueries({
        queryKey: ["orgTemplates"],
      });
      queryClient.invalidateQueries({
        queryKey: ["workflow", variables.workflowPermanentId],
      });
      toast({
        title: variables.isTemplate
          ? "Saved as template"
          : "Removed from templates",
        variant: "success",
      });
    },
    onError: (error: AxiosError) => {
      toast({
        variant: "destructive",
        title: "Failed to update template status",
        description: error.message,
      });
    },
  });

  function clone() {
    const { request, blankedHeaderNames } = convertForDuplicate(workflow);
    createWorkflowMutation.mutate({
      ...request,
      _note: blankedHeadersToast(blankedHeaderNames, "duplicate"),
    });
  }

  function toggleTemplate() {
    templateMutation.mutate({
      workflowPermanentId: workflow.workflow_permanent_id,
      isTemplate: !workflow.is_template,
    });
  }

  function exportAs(type: "json" | "yaml") {
    const fileName = `${workflow.title}.${type}`;
    const { request, blankedHeaderNames } = convertForExport(workflow);
    const contents =
      type === "json"
        ? JSON.stringify(request, null, 2)
        : toBackendYaml(request);
    downloadFile(fileName, contents);
    toastBlankedHeaders(blankedHeaderNames, "export");
  }

  function deleteWorkflow(options?: { onSuccess?: () => void }) {
    deleteWorkflowMutation.mutate(workflow.workflow_permanent_id, {
      onSuccess: options?.onSuccess,
    });
  }

  return {
    clone,
    toggleTemplate,
    exportAs,
    deleteWorkflow,
    isDeleting: deleteWorkflowMutation.isPending,
    isTogglingTemplate: templateMutation.isPending,
  };
}

export {
  blankedHeadersNote,
  blankedHeadersToast,
  convertForDuplicate,
  convertForExport,
  toastBlankedHeaders,
  useWorkflowRowActions,
};
