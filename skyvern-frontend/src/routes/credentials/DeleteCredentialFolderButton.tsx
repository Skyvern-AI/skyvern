import { TrashSolidIcon } from "@/components/icons/TrashSolidIcon";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { useState } from "react";
import { useDeleteCredentialFolderMutation } from "./hooks/useCredentialFolderMutations";

type Props = {
  dialog?: { open: boolean; onOpenChange: (open: boolean) => void };
  folderId: string;
  folderTitle: string;
};

function DeleteCredentialFolderButton({
  dialog,
  folderId,
  folderTitle,
}: Props) {
  const [localOpen, setLocalOpen] = useState(false);
  const isDialogOpen = dialog?.open ?? localOpen;
  const setIsDialogOpen = dialog?.onOpenChange ?? setLocalOpen;
  const { mutate: deleteFolder, isPending: isDeleteFolderPending } =
    useDeleteCredentialFolderMutation();

  return (
    <>
      {!dialog && (
        <TooltipProvider>
          <Tooltip>
            <TooltipTrigger asChild>
              <button
                onClick={(e) => {
                  e.stopPropagation();
                  setIsDialogOpen(true);
                }}
                className="rounded p-1.5 text-red-400 transition-colors hover:bg-red-500/20 hover:text-red-300"
                aria-label="Delete folder"
              >
                <TrashSolidIcon className="h-4 w-4" />
              </button>
            </TooltipTrigger>
            <TooltipContent>Delete Folder</TooltipContent>
          </Tooltip>
        </TooltipProvider>
      )}
      <ConfirmDialog
        open={isDialogOpen}
        onOpenChange={(open) => {
          if (!open) {
            setIsDialogOpen(false);
          }
        }}
        title={`Delete folder: ${folderTitle}?`}
        description={
          <p>The credentials in this folder will be unassigned, not deleted.</p>
        }
        reversible
        isPending={isDeleteFolderPending}
        onConfirm={() =>
          deleteFolder(
            { folderId },
            { onSuccess: () => setIsDialogOpen(false) },
          )
        }
      />
    </>
  );
}

export { DeleteCredentialFolderButton };
