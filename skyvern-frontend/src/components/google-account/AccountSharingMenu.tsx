import { useState } from "react";
import type { GoogleOAuthCredential } from "@/api/types";
import { CheckIcon, ChevronDownIcon, ReloadIcon } from "@radix-ui/react-icons";
import {
  DropdownMenu,
  DropdownMenuTrigger,
  DropdownMenuContent,
  DropdownMenuRadioGroup,
  DropdownMenuItem,
} from "@/components/ui/dropdown-menu";
import { oauthAccountLabel } from "@/hooks/useGoogleOAuthCredentials";
import { cn } from "@/util/utils";
import { SharingLabel } from "./AccountSharingText";
import { useAccountSharing, sharingWords } from "./useAccountSharing";

export function AccountSharingMenu({
  credential,
  variant = "text",
}: {
  credential: GoogleOAuthCredential;
  variant?: "text" | "field";
}) {
  const {
    visible,
    sharing,
    organizationName,
    canChange,
    isSaving,
    setSharing,
  } = useAccountSharing(credential);
  const [open, setOpen] = useState(false);
  if (!visible) return null;
  const field = variant === "field";
  // While a choice is saved, the control keeps its place and the focus.
  const isControl = canChange || isSaving;
  const label = (
    <SharingLabel
      sharing={sharing}
      organizationName={organizationName}
      className={cn(
        "max-w-full text-sm",
        field && isControl && "text-foreground",
      )}
    />
  );
  if (!isControl) return label;
  return (
    <DropdownMenu
      modal={false}
      open={open}
      onOpenChange={(next) => setOpen(next && !isSaving)}
    >
      <DropdownMenuTrigger asChild>
        <button
          type="button"
          aria-busy={isSaving}
          aria-label={`Who can use ${field ? "it" : oauthAccountLabel(credential, [])}: ${sharingWords(sharing, organizationName)}`}
          className={cn(
            "flex min-w-0 items-center gap-2 rounded-md max-md:min-h-10",
            field
              ? "h-9 w-full justify-between border border-input px-3 shadow-sm"
              : "-ml-2 h-7 px-2 hover:bg-accent focus-visible:bg-accent data-[state=open]:bg-accent max-md:-mr-2",
            isSaving && "opacity-60",
          )}
        >
          {label}
          {isSaving ? (
            <ReloadIcon className="size-3.5 shrink-0 animate-spin text-muted-foreground" />
          ) : (
            <ChevronDownIcon className="size-3.5 shrink-0 text-muted-foreground" />
          )}
        </button>
      </DropdownMenuTrigger>
      <DropdownMenuContent
        align="end"
        className="w-[290px] max-w-[calc(100vw-24px)] p-1.5"
      >
        <DropdownMenuRadioGroup value={sharing}>
          {(["organization", "only-you"] as const).map((option) => (
            <DropdownMenuItem
              key={option}
              role="menuitemradio"
              aria-checked={sharing === option}
              onSelect={() => setSharing(option)}
              className="relative block py-2 pl-9 [overflow-wrap:anywhere] aria-checked:bg-accent"
            >
              {sharing === option && (
                <CheckIcon
                  aria-hidden
                  className="absolute left-2.5 top-2.5 size-4"
                />
              )}
              <span className="block">
                {sharingWords(option, organizationName)}
              </span>
              <span className="block text-xs text-muted-foreground max-md:text-[13px]">
                {option === "organization"
                  ? `Any run in ${organizationName} can use it.`
                  : "Only your runs can use it."}
              </span>
            </DropdownMenuItem>
          ))}
        </DropdownMenuRadioGroup>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
