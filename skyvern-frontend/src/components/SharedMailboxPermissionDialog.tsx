import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import type { AddedMailPermission } from "@/hooks/useMicrosoftReconnectPolicy";

const COPY: Record<AddedMailPermission, { title: string; effect: string }> = {
  send: {
    title: "Enable sending on a shared account?",
    effect: "send email as this mailbox",
  },
  organize: {
    title: "Enable email organization on a shared account?",
    effect: "change and organize this mailbox's email",
  },
  send_organize: {
    title: "Enable sending and email organization on a shared account?",
    effect: "send email as this mailbox, and change and organize its email",
  },
};

export type SharedMailboxPermissionDialogProps = {
  permission: AddedMailPermission | null;
  onCancel: () => void;
  onConfirm: () => void;
};

export function SharedMailboxPermissionDialog({
  permission,
  onCancel,
  onConfirm,
}: SharedMailboxPermissionDialogProps) {
  const copy = COPY[permission ?? "send"];
  return (
    <ConfirmDialog
      open={permission !== null}
      onOpenChange={(open) => {
        if (!open) onCancel();
      }}
      title={copy.title}
      description={`Every run in this organization, including API-key runs, will be able to ${copy.effect}.`}
      reversible
      confirmLabel="Continue"
      confirmVariant="default"
      onConfirm={onConfirm}
    />
  );
}
