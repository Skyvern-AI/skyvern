import { type ReactNode } from "react";
import { PhoneCard, PhoneCardIcon } from "@/components/phone/PhoneList";
import { RowActionsKebab } from "@/components/RowActions";
import { copyRowAction } from "@/routes/browserSessions/copyRowAction";
import { getHostname } from "@/util/getHostname";

type Props = {
  title: string;
  icon: ReactNode;
  url?: string | null;
  itemId: string;
  vaultName?: string;
  vaultId?: string;
  collectionId?: string | null;
};

export function VaultPhoneCard({
  title,
  icon,
  url,
  itemId,
  vaultName,
  vaultId,
  collectionId,
}: Props) {
  const host = url && getHostname(url);
  const actions = [copyRowAction("Copy item ID", itemId)];
  if (vaultId) actions.push(copyRowAction("Copy vault ID", vaultId));
  if (collectionId)
    actions.push(copyRowAction("Copy collection ID", collectionId));
  return (
    <PhoneCard
      title={title}
      leading={<PhoneCardIcon>{icon}</PhoneCardIcon>}
      trailing={
        <RowActionsKebab items={actions} ariaLabel={`Actions for ${title}`} />
      }
    >
      <span className="[overflow-wrap:anywhere]">
        {[vaultName, host].filter(Boolean).join(" · ") || "Read-only login"}
      </span>
    </PhoneCard>
  );
}
