import { Pencil1Icon } from "@radix-ui/react-icons";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { useWorkflowPermanentId } from "@/routes/workflows/WorkflowPermanentIdContext";
import { usePageSlots } from "@/store/PageSlots";
import { useTemplateEditStore } from "@/store/TemplateEditStore";
import { useWorkflowPresentationStore } from "@/store/WorkflowPresentationStore";

import { useGlobalWorkflowsQuery } from "../hooks/useGlobalWorkflowsQuery";

function EditTemplateButton() {
  const workflowPermanentId = useWorkflowPermanentId();
  const { data: globalWorkflows } = useGlobalWorkflowsQuery();
  const organizationId = usePageSlots().permissions?.data?.organization_id;
  const template = globalWorkflows?.find(
    (w) => w.workflow_permanent_id === workflowPermanentId,
  );

  if (!template || template.organization_id !== organizationId) {
    return null;
  }

  return (
    <Dialog>
      <DialogTrigger asChild>
        <Button size="lg" variant="outline" className="max-lg:px-2.5">
          <Pencil1Icon className="mr-3 h-6 w-6 max-lg:mr-0" />
          <span className="max-lg:sr-only">Edit template</span>
        </Button>
      </DialogTrigger>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Edit this template for everyone?</DialogTitle>
          <DialogDescription>
            This agent is a template in the gallery. What you save here reaches
            everyone who uses the template from then on. Copies that people
            already made stay as they are.
          </DialogDescription>
        </DialogHeader>
        <DialogFooter>
          <DialogClose asChild>
            <Button variant="secondary">Cancel</Button>
          </DialogClose>
          <DialogClose asChild>
            <Button
              onClick={() => {
                // A locked template shows the canvas, never the Doc: keep what is on the screen.
                useWorkflowPresentationStore
                  .getState()
                  .showVisualUnremembered();
                useTemplateEditStore.setState({
                  workflowPermanentId: template.workflow_permanent_id,
                });
              }}
            >
              Edit template
            </Button>
          </DialogClose>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

export { EditTemplateButton };
