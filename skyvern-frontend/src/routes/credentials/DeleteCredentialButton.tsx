import { useState } from "react";

import { getClient } from "@/api/AxiosClient";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { AdminOnlyTooltip } from "@/components/AdminOnlyTooltip";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { toast } from "@/components/ui/use-toast";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { AxiosError } from "axios";
import { TrashIcon } from "@radix-ui/react-icons";
import { CredentialApiResponse } from "@/api/types";
import { useHasCapability } from "@/store/PageSlots";
type Props = {
  dialog?: { open: boolean; onOpenChange: (open: boolean) => void };
  credential: CredentialApiResponse;
};

function DeleteCredentialButton({ dialog, credential }: Props) {
  const credentialGetter = useCredentialGetter();
  const queryClient = useQueryClient();
  const canDelete = useHasCapability("credential.delete");
  const [localOpen, setLocalOpen] = useState(false);
  const open = dialog?.open ?? localOpen;
  const setOpen = dialog?.onOpenChange ?? setLocalOpen;

  const deleteCredentialMutation = useMutation({
    mutationFn: async (id: string) => {
      const client = await getClient(credentialGetter);
      return client.delete(`/credentials/${id}`);
    },
    onSuccess: () => {
      queryClient.invalidateQueries({
        queryKey: ["credentials"],
      });
      setOpen(false);
      toast({
        title: "Credential deleted",
        variant: "success",
        description: "The credential has been deleted.",
      });
    },
    onError: (error: AxiosError) => {
      toast({
        variant: "destructive",
        title: "Failed to delete credential",
        description: error.message,
      });
    },
  });

  return (
    <>
      {!dialog && (
        <AdminOnlyTooltip allowed={canDelete}>
          <TooltipProvider>
            <Tooltip>
              <TooltipTrigger asChild>
                <Button
                  size="icon"
                  variant="tertiary"
                  className="h-8 w-9"
                  aria-label="Delete credential"
                  disabled={!canDelete}
                  onClick={() => setOpen(true)}
                >
                  <TrashIcon className="size-5" />
                </Button>
              </TooltipTrigger>
              <TooltipContent>Delete Credential</TooltipContent>
            </Tooltip>
          </TooltipProvider>
        </AdminOnlyTooltip>
      )}
      <ConfirmDialog
        open={open}
        onOpenChange={setOpen}
        title="Delete credential?"
        description={
          <p>
            The credential{" "}
            <span className="font-bold text-primary">{credential.name}</span>{" "}
            will be permanently deleted.
          </p>
        }
        reversibilityNote="The Skyvern team can't restore a credential once it's deleted."
        isPending={deleteCredentialMutation.isPending}
        confirmDisabled={!canDelete}
        onConfirm={() => {
          if (canDelete) {
            deleteCredentialMutation.mutate(credential.credential_id);
          }
        }}
      />
    </>
  );
}

export { DeleteCredentialButton };
