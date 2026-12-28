import { useRef, useState } from "react";
import { Link } from "react-router-dom";

import { DisabledReasonMenuItem } from "@/components/DisabledReasonMenuItem";
import { GarbageIcon } from "@/components/icons/GarbageIcon";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuPortal,
  DropdownMenuSeparator,
  DropdownMenuSub,
  DropdownMenuSubContent,
  DropdownMenuSubTrigger,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import {
  BarChartIcon,
  BookmarkFilledIcon,
  BookmarkIcon,
  CopyIcon,
  DotsHorizontalIcon,
  DownloadIcon,
  MixerHorizontalIcon,
} from "@radix-ui/react-icons";
import {
  WorkflowFindingsButton,
  WorkflowFindingsMenuItem,
} from "@/components/WorkflowFindingsSlot";
import { useWorkflowDeleteAccess } from "./hooks/useWorkflowDeleteAccess";
import { useWorkflowRowActions } from "./hooks/useWorkflowRowActions";
import { WorkflowApiResponse } from "./types/workflowTypes";

type Props = {
  workflow: WorkflowApiResponse;
  onSuccessfullyDeleted?: () => void;
  hasParameters?: boolean;
  parametersExpanded?: boolean;
  onToggleParameters?: () => void;
  analyticsPath?: string;
};

function WorkflowActions({
  workflow,
  onSuccessfullyDeleted,
  hasParameters,
  parametersExpanded,
  onToggleParameters,
  analyticsPath,
}: Props) {
  const {
    clone,
    toggleTemplate,
    exportAs,
    deleteWorkflow,
    isDeleting,
    isTogglingTemplate,
  } = useWorkflowRowActions(workflow);
  const [deleteOpen, setDeleteOpen] = useState(false);
  const [issueLogOpen, setIssueLogOpen] = useState(false);
  const menuButtonRef = useRef<HTMLButtonElement>(null);
  const deleteAccess = useWorkflowDeleteAccess();
  const canDelete = deleteAccess.canDelete(workflow.original_created_by);

  return (
    <>
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <Button
            ref={menuButtonRef}
            size="icon"
            variant="ghost"
            className="text-muted-foreground hover:text-foreground"
            aria-label="More actions"
          >
            <DotsHorizontalIcon className="h-4 w-4" />
          </Button>
        </DropdownMenuTrigger>
        <DropdownMenuContent>
          {onToggleParameters ? (
            <>
              <DropdownMenuItem
                onSelect={() => onToggleParameters()}
                disabled={!hasParameters}
                className="p-2"
              >
                <MixerHorizontalIcon className="mr-2 h-4 w-4" />
                {hasParameters
                  ? parametersExpanded
                    ? "Hide parameters"
                    : "Show parameters"
                  : "No parameters"}
              </DropdownMenuItem>
              <DropdownMenuSeparator />
            </>
          ) : null}
          {analyticsPath ? (
            <>
              <DropdownMenuItem asChild className="p-2">
                <Link to={analyticsPath}>
                  <BarChartIcon className="mr-2 h-4 w-4" />
                  Analytics
                </Link>
              </DropdownMenuItem>
              <WorkflowFindingsMenuItem
                workflowPermanentId={workflow.workflow_permanent_id}
                onSelect={() => setIssueLogOpen(true)}
                className="p-2"
              />
              <DropdownMenuSeparator />
            </>
          ) : null}
          <DropdownMenuItem onSelect={() => clone()} className="p-2">
            <CopyIcon className="mr-2 h-4 w-4" />
            Duplicate Agent
          </DropdownMenuItem>
          <DropdownMenuItem
            onSelect={() => toggleTemplate()}
            className="p-2"
            disabled={isTogglingTemplate}
          >
            {workflow.is_template ? (
              <BookmarkFilledIcon className="mr-2 h-4 w-4" />
            ) : (
              <BookmarkIcon className="mr-2 h-4 w-4" />
            )}
            {workflow.is_template
              ? "Remove from Templates"
              : "Save as Template"}
          </DropdownMenuItem>
          <DropdownMenuSeparator />
          <DropdownMenuSub>
            <DropdownMenuSubTrigger>
              <DownloadIcon className="mr-2 h-4 w-4" />
              Export as...
            </DropdownMenuSubTrigger>
            <DropdownMenuPortal>
              <DropdownMenuSubContent>
                <DropdownMenuItem onSelect={() => exportAs("yaml")}>
                  YAML
                </DropdownMenuItem>
                <DropdownMenuItem onSelect={() => exportAs("json")}>
                  JSON
                </DropdownMenuItem>
              </DropdownMenuSubContent>
            </DropdownMenuPortal>
          </DropdownMenuSub>
          {canDelete ? (
            <DropdownMenuItem
              className="p-2"
              onSelect={() => setDeleteOpen(true)}
            >
              <GarbageIcon className="mr-2 h-4 w-4 text-destructive" />
              Delete Agent
            </DropdownMenuItem>
          ) : (
            <DisabledReasonMenuItem
              item={DropdownMenuItem}
              className="p-2"
              icon={<GarbageIcon className="mr-2 h-4 w-4 text-destructive" />}
              label="Delete Agent"
              reason={deleteAccess.deniedReason}
            />
          )}
        </DropdownMenuContent>
      </DropdownMenu>
      <ConfirmDialog
        open={deleteOpen}
        onOpenChange={setDeleteOpen}
        title="Delete agent?"
        description={
          <p>
            The agent{" "}
            <span className="font-semibold text-primary">{workflow.title}</span>{" "}
            will be permanently deleted.
          </p>
        }
        isPending={isDeleting}
        onConfirm={() => deleteWorkflow({ onSuccess: onSuccessfullyDeleted })}
      />
      <WorkflowFindingsButton
        workflowPermanentId={workflow.workflow_permanent_id}
        title={workflow.title}
        surface="list"
        placement="header"
        open={issueLogOpen}
        onOpenChange={setIssueLogOpen}
        returnFocus={() => menuButtonRef.current?.focus()}
      />
    </>
  );
}

export { WorkflowActions };
