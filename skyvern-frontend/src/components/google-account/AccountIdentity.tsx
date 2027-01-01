import type { ReactNode } from "react";
import type { GoogleOAuthCredential } from "@/api/types";
import { usePageSlots } from "@/store/PageSlots";
import { stripBidiIsolates } from "@/util/bidiText";
import { cn } from "@/util/utils";
import { AccountSharingText } from "./AccountSharingText";

export type Identity = {
  credential_name: string;
  email_address?: string | null;
};

// The dot stands left of a fact. At the start of a line it is outside the box, which hides it.
const factClass =
  "relative min-w-0 truncate pl-3 before:absolute before:left-1 before:content-['·']";

export function AccountIdentity({
  account,
  extra,
  picker = false,
}: {
  account: Identity;
  extra?: ReactNode;
  // One line under the name. In a list, a fact that does not fit goes to a new line.
  picker?: boolean;
}) {
  const name = stripBidiIsolates(
    account.credential_name || account.email_address || "Unnamed account",
  );
  const email =
    account.email_address && account.email_address !== name
      ? account.email_address
      : null;
  return (
    <span
      className={cn(
        "ph-no-capture block min-w-0 overflow-hidden text-left",
        picker ? "flex-1" : "flex-[1_1_12rem]",
      )}
      data-private
    >
      <bdi
        className={cn(
          "block truncate text-sm text-foreground",
          picker ? "font-normal" : "font-medium",
        )}
      >
        {name}
      </bdi>
      {(email || extra) && (
        <span
          className={cn(
            "-ml-3 flex items-center text-xs leading-[18px] text-muted-foreground max-md:text-[13px]",
            !picker && "flex-wrap",
          )}
        >
          {email && (
            <bdi
              className={cn("ph-no-capture max-w-full", factClass)}
              data-private
            >
              {email}
            </bdi>
          )}
          {extra && (
            <span
              className={cn(
                "flex",
                factClass,
                picker ? "max-w-[70%] shrink-0" : "max-w-full",
              )}
            >
              {extra}
            </span>
          )}
        </span>
      )}
    </span>
  );
}

export function PickerIdentity({
  account,
  google,
  note,
  closed = false,
}: {
  account: Identity;
  google?: GoogleOAuthCredential;
  // Stands behind the address in an open list.
  note?: string;
  closed?: boolean;
}) {
  const { useOrganizationName } = usePageSlots();
  const sharing =
    google && useOrganizationName ? (
      <AccountSharingText
        credential={google}
        className={
          closed
            ? "max-w-full"
            : "max-w-[60%] shrink-0 text-sm max-md:max-w-full"
        }
      />
    ) : null;
  return closed ? (
    <AccountIdentity picker account={account} extra={sharing} />
  ) : (
    <span className="flex w-full min-w-0 flex-1 items-center gap-2 max-md:flex-col max-md:items-stretch max-md:gap-0.5">
      <AccountIdentity
        picker
        account={account}
        extra={note && <span className="truncate">{note}</span>}
      />
      {sharing}
    </span>
  );
}

export const accountTriggerClass =
  "h-auto min-h-9 gap-2 text-left max-md:min-h-10 [&>span]:min-w-0 [&>span]:flex-1 [&>span]:line-clamp-none [&>svg]:shrink-0";
