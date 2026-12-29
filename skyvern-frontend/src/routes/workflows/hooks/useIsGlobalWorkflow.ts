import { useWorkflowPermanentId } from "@/routes/workflows/WorkflowPermanentIdContext";
import { useTemplateEditStore } from "@/store/TemplateEditStore";

import { useGlobalWorkflowsQuery } from "./useGlobalWorkflowsQuery";

// Global (read-only) workflows can't be edited in place — the header offers
// "Make a Copy" instead. Editing surfaces gate on this.
export function useIsGlobalWorkflow(): boolean {
  return useGlobalWorkflowStatus() ?? false;
}

// undefined until the global-workflows list loads; a failed load, and an agent
// whose owner opened it for editing, read as not global.
export function useGlobalWorkflowStatus(): boolean | undefined {
  const workflowPermanentId = useWorkflowPermanentId();
  const { data: globalWorkflows, isPending } = useGlobalWorkflowsQuery();
  const editedTemplateId = useTemplateEditStore((s) => s.workflowPermanentId);
  if (isPending) return undefined;
  return Boolean(
    workflowPermanentId !== editedTemplateId &&
    globalWorkflows?.some(
      (w) => w.workflow_permanent_id === workflowPermanentId,
    ),
  );
}
