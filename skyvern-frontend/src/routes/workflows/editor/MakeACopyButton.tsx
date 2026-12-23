import { CopyIcon, ReloadIcon } from "@radix-ui/react-icons";
import { useWorkflowPermanentId } from "@/routes/workflows/WorkflowPermanentIdContext";

import { Button } from "@/components/ui/button";

import { useCreateWorkflowMutation } from "../hooks/useCreateWorkflowMutation";
import { useGlobalWorkflowsQuery } from "../hooks/useGlobalWorkflowsQuery";
import { convert } from "./workflowEditorUtils";

function MakeACopyButton() {
  const workflowPermanentId = useWorkflowPermanentId();
  const { data: globalWorkflows } = useGlobalWorkflowsQuery();
  const createWorkflowMutation = useCreateWorkflowMutation();

  const handleClick = () => {
    const workflow = globalWorkflows?.find(
      (w) => w.workflow_permanent_id === workflowPermanentId,
    );
    if (!workflow) {
      return;
    }
    createWorkflowMutation.mutate({
      ...convert(workflow, { asNewWorkflow: true }),
      mask_secrets: true,
    });
  };

  return (
    <Button size="lg" className="max-[719px]:px-2.5" onClick={handleClick}>
      {createWorkflowMutation.isPending ? (
        <ReloadIcon className="mr-3 h-6 w-6 animate-spin max-[719px]:mr-2" />
      ) : (
        <CopyIcon className="mr-3 h-6 w-6 max-[719px]:mr-2" />
      )}
      <span>
        Make a Copy<span className="max-[719px]:sr-only"> to Edit</span>
      </span>
    </Button>
  );
}

export { MakeACopyButton };
