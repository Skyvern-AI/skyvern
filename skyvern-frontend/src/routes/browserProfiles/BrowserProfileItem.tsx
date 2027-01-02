import { useIsBelowMd } from "@/hooks/useIsBelowMd";
import {
  PhoneCard,
  PhoneCardIcon,
  PhoneCardMeta,
} from "@/components/phone/PhoneList";
import { KeyIcon } from "@/components/icons/KeyIcon";
import { RowActionsKebab } from "@/components/RowActions";
import { copyRowAction } from "@/routes/browserSessions/copyRowAction";
import { useState } from "react";
import {
  Pencil1Icon,
  UpdateIcon,
  TrashIcon,
  PersonIcon,
  LightningBoltIcon,
} from "@radix-ui/react-icons";
import { useNavigate } from "react-router-dom";

import { BrowserProfileApiResponse } from "@/api/types";
import { CopyButton } from "@/components/CopyButton";
import { SelectionCheckboxCell } from "@/components/SelectionCheckbox";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { TableCell, TableRow } from "@/components/ui/table";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { basicTimeFormat, compactLocalDateTime } from "@/util/timeFormat";

import {
  BROWSER_PROFILE_ROLE_BADGE,
  BROWSER_PROFILE_ROLE_TOOLTIP,
  getBrowserProfileRole,
} from "./browserProfileRole";
import { DeleteBrowserProfileButton } from "./DeleteBrowserProfileButton";
import { RefreshBrowserProfileButton } from "./RefreshBrowserProfileButton";
import { RenameBrowserProfileDialog } from "./RenameBrowserProfileDialog";

type Props = {
  profile: BrowserProfileApiResponse;
  index?: number;
  selected?: boolean;
  hasSelection?: boolean;
  onSelect?: (index: number, shiftKey: boolean) => void;
};

function BrowserProfileItem({
  profile,
  index = -1,
  selected = false,
  hasSelection = false,
  onSelect,
}: Props) {
  const isPhone = useIsBelowMd();
  const [dialog, setDialog] = useState<"refresh" | "delete" | null>(null);
  const navigate = useNavigate();
  const [renameOpen, setRenameOpen] = useState(false);
  const role = getBrowserProfileRole(profile);
  const badgeTooltip =
    role === "credential" && profile.linked_credential_name
      ? `${BROWSER_PROFILE_ROLE_TOOLTIP.credential} Linked to ${profile.linked_credential_name}.`
      : BROWSER_PROFILE_ROLE_TOOLTIP[role];

  if (isPhone) {
    const Icon = {
      plain: PersonIcon,
      credential: KeyIcon,
      workflow_memory: LightningBoltIcon,
    }[role];
    const browser = profile.source_browser_type;
    const selection =
      onSelect && index >= 0
        ? {
            active: hasSelection,
            selected,
            onToggle: () => onSelect(index, false),
            label: `Select ${profile.name}`,
          }
        : undefined;
    return (
      <>
        <PhoneCard
          to={`/browser-profiles/${profile.browser_profile_id}`}
          leading={
            <PhoneCardIcon>
              <Icon className="size-[18px]" />
            </PhoneCardIcon>
          }
          title={profile.name}
          selection={selection}
          trailing={
            <RowActionsKebab
              ariaLabel={`Actions for ${profile.name}`}
              items={[
                {
                  kind: "item",
                  label: "Refresh profile",
                  icon: <UpdateIcon className="mr-2 size-4" />,
                  disabled: Boolean(profile.deleted_at),
                  onSelect: () => setDialog("refresh"),
                },
                {
                  kind: "item",
                  label: "Rename",
                  icon: <Pencil1Icon className="mr-2 size-4" />,
                  onSelect: () => setRenameOpen(true),
                },
                copyRowAction("Copy profile ID", profile.browser_profile_id),
                {
                  kind: "item",
                  label: "Delete",
                  destructive: true,
                  icon: <TrashIcon className="mr-2 size-4" />,
                  onSelect: () => setDialog("delete"),
                },
              ]}
            />
          }
        >
          {profile.description && (
            <span className="line-clamp-2 [overflow-wrap:anywhere]">
              {profile.description}
            </span>
          )}
          <PhoneCardMeta>
            <span className="font-medium capitalize text-foreground/80">
              {BROWSER_PROFILE_ROLE_BADGE[role]}
            </span>
            {browser && (
              <span className="max-w-full truncate capitalize">
                {browser === "msedge" ? "Edge" : browser}
              </span>
            )}
            <span>{compactLocalDateTime(profile.created_at)}</span>
          </PhoneCardMeta>
        </PhoneCard>
        <RenameBrowserProfileDialog
          profile={profile}
          open={renameOpen}
          onOpenChange={setRenameOpen}
        />
        <RefreshBrowserProfileButton
          profile={profile}
          dialog={{
            open: dialog === "refresh",
            onOpenChange: (open) => setDialog(open ? "refresh" : null),
          }}
        />
        <DeleteBrowserProfileButton
          profile={profile}
          dialog={{
            open: dialog === "delete",
            onOpenChange: (open) => setDialog(open ? "delete" : null),
          }}
        />
      </>
    );
  }
  const handleRowClick = (event: React.MouseEvent<HTMLTableRowElement>) => {
    if (event.ctrlKey || event.metaKey) {
      window.open(
        `${window.location.origin}/browser-profiles/${profile.browser_profile_id}`,
        "_blank",
        "noopener,noreferrer",
      );
      return;
    }
    navigate(`/browser-profiles/${profile.browser_profile_id}`);
  };

  const stopRowClick = (event: React.MouseEvent<HTMLElement>) => {
    event.stopPropagation();
  };

  return (
    <TableRow
      className="group/row cursor-pointer"
      data-state={selected ? "selected" : undefined}
      onClick={handleRowClick}
    >
      {onSelect && (
        <SelectionCheckboxCell
          index={index}
          checked={selected}
          hasSelection={hasSelection}
          onSelect={onSelect}
          ariaLabel={`Select ${profile.name}`}
        />
      )}
      <TableCell className="truncate">
        <div className="flex min-w-0 flex-col gap-0.5">
          <div className="flex min-w-0 items-center gap-2">
            <span className="truncate" title={profile.name}>
              {profile.name}
            </span>
            <TooltipProvider>
              <Tooltip>
                <TooltipTrigger asChild>
                  <span
                    tabIndex={0}
                    className="shrink-0 rounded-full outline-none focus-visible:ring-2 focus-visible:ring-ring"
                  >
                    <Badge variant="secondary">
                      {BROWSER_PROFILE_ROLE_BADGE[role]}
                    </Badge>
                  </span>
                </TooltipTrigger>
                <TooltipContent>{badgeTooltip}</TooltipContent>
              </Tooltip>
            </TooltipProvider>
          </div>
          <div
            className="flex min-w-0 items-center gap-1 text-xs text-muted-foreground"
            onClick={stopRowClick}
          >
            <span
              className="truncate font-mono"
              title={profile.browser_profile_id}
            >
              {profile.browser_profile_id}
            </span>
            <CopyButton
              value={profile.browser_profile_id}
              className="size-5 shrink-0"
            />
          </div>
        </div>
      </TableCell>
      <TableCell className="truncate text-muted-foreground">
        {profile.description ? (
          <span title={profile.description}>{profile.description}</span>
        ) : null}
      </TableCell>
      <TableCell className="truncate text-muted-foreground">
        {profile.source_browser_type}
      </TableCell>
      <TableCell
        className="text-muted-foreground"
        title={basicTimeFormat(profile.created_at)}
      >
        {compactLocalDateTime(profile.created_at)}
      </TableCell>
      <TableCell onClick={stopRowClick}>
        <div className="flex justify-end gap-2">
          <RefreshBrowserProfileButton profile={profile} />
          <TooltipProvider>
            <Tooltip>
              <TooltipTrigger asChild>
                <Button
                  size="icon"
                  variant="ghost"
                  onClick={() => setRenameOpen(true)}
                  aria-label="Rename browser profile"
                  className="text-muted-foreground hover:text-foreground"
                >
                  <Pencil1Icon className="h-4 w-4" />
                </Button>
              </TooltipTrigger>
              <TooltipContent>Rename Browser Profile</TooltipContent>
            </Tooltip>
          </TooltipProvider>
          <DeleteBrowserProfileButton profile={profile} />
        </div>
        <RenameBrowserProfileDialog
          profile={profile}
          open={renameOpen}
          onOpenChange={setRenameOpen}
        />
      </TableCell>
    </TableRow>
  );
}

export { BrowserProfileItem };
