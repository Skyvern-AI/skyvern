import { BellIcon } from "@radix-ui/react-icons";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuCheckboxItem,
  DropdownMenuContent,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { ControlTooltip } from "@/routes/workflows/studio/ControlTooltip";
import { inDesktopApp } from "@/routes/workflows/studio/panes";
import { useStudioPaneCompact } from "@/routes/workflows/studio/StudioShellContext";
import { cn } from "@/util/utils";

import {
  readNotificationPermission,
  type PermissionState,
  type WatchedRunStatuses,
} from "./useRunStatusNotifications";

const deadStatuses = [
  "completed",
  "failed",
  "terminated",
  "timed_out",
  "canceled",
] as const;

const liveStatuses = ["running", "paused"] as const;

type EndingStatus = (typeof deadStatuses)[number];
type LiveStatus = (typeof liveStatuses)[number];
type WatchableStatus = EndingStatus | LiveStatus;

const statusLabels: Record<WatchableStatus, string> = {
  running: "Running",
  paused: "Paused",
  completed: "Completed",
  failed: "Failed",
  terminated: "Terminated",
  timed_out: "Timed out",
  canceled: "Canceled",
};

const MENU_ITEM_CLASS =
  "cursor-pointer rounded py-1.5 pl-7 pr-3 text-xs font-medium text-muted-foreground focus:text-foreground";

interface Props {
  visible: boolean;
  watched: WatchedRunStatuses;
  onWatchedChange: (next: WatchedRunStatuses) => void;
}

function WorkflowRunStatusAlert({ visible, watched, onWatchedChange }: Props) {
  const compact = useStudioPaneCompact();
  const statusesWatched = watched;
  const setStatusesWatched = (
    update: (prev: WatchedRunStatuses) => Set<string>,
  ) => onWatchedChange(update(watched));
  const [permission, setPermission] = useState<PermissionState>(
    readNotificationPermission,
  );

  const hasAllEndingStatuses = deadStatuses.every((s) =>
    statusesWatched.has(s),
  );

  // Re-read on every open so a permission the user changed in browser settings
  // takes effect without a reload.
  function syncPermission() {
    const current = readNotificationPermission();

    if (current === "default") {
      Notification.requestPermission().then(setPermission);
      return;
    }

    setPermission(current);
  }

  function toggleStatus(watched: WatchableStatus, checked: boolean) {
    setStatusesWatched((prev) => {
      const next = new Set(prev);

      if (checked) {
        next.add(watched);
      } else {
        next.delete(watched);
      }

      return next;
    });
  }

  function statusItem(watched: WatchableStatus) {
    return (
      <DropdownMenuCheckboxItem
        key={watched}
        className={MENU_ITEM_CLASS}
        checked={statusesWatched.has(watched)}
        // Keep the menu open: picking statuses is a multi-select, and Radix
        // closes on select by default.
        onSelect={(event) => event.preventDefault()}
        onCheckedChange={(checked) => toggleStatus(watched, checked === true)}
      >
        {statusLabels[watched]}
      </DropdownMenuCheckboxItem>
    );
  }

  if (!visible) {
    return null;
  }

  const watchedCount = statusesWatched.size;
  const showsNotification = permission !== "unsupported";
  const watchedSummary = [
    ...liveStatuses
      .filter((s) => statusesWatched.has(s))
      .map((s) => statusLabels[s].toLowerCase()),
    ...(hasAllEndingStatuses
      ? ["finished"]
      : deadStatuses
          .filter((s) => statusesWatched.has(s))
          .map((s) => statusLabels[s].toLowerCase())),
  ].join(", ");

  return (
    <DropdownMenu
      onOpenChange={(open) => {
        if (open) {
          syncPermission();
        }
      }}
    >
      <ControlTooltip
        content={
          <span className="block max-w-[260px]">
            {watchedCount > 0
              ? `Plays a sound${showsNotification ? " and shows a desktop notification" : ""} when this run is ${watchedSummary}.`
              : `Play a sound${showsNotification ? " and show a desktop notification" : ""} when this run reaches a status you pick.`}
          </span>
        }
      >
        <DropdownMenuTrigger asChild>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            aria-label={
              watchedCount > 0
                ? `Notify, ${watchedCount} ${watchedCount === 1 ? "status" : "statuses"} selected`
                : "Notify"
            }
            className={cn(
              "h-7 shrink-0 gap-1.5 px-1.5 text-xs font-medium text-muted-foreground hover:bg-accent hover:text-accent-foreground",
              watchedCount > 0 && "text-foreground",
            )}
          >
            <BellIcon className="h-3.5 w-3.5" aria-hidden />
            {compact ? null : "Notify"}
            {watchedCount > 0 ? (
              <span
                aria-hidden
                className="inline-flex h-4 min-w-[1rem] items-center justify-center rounded bg-foreground px-1 text-[10px] font-semibold tabular-nums text-background"
              >
                {watchedCount}
              </span>
            ) : null}
          </Button>
        </DropdownMenuTrigger>
      </ControlTooltip>
      <DropdownMenuContent align="end" sideOffset={6} className="w-56">
        <DropdownMenuLabel className="px-2 py-1.5 text-[11px] font-normal text-muted-foreground">
          Notify me when this run is
        </DropdownMenuLabel>
        {liveStatuses.map(statusItem)}
        <DropdownMenuSeparator />
        <DropdownMenuCheckboxItem
          className={MENU_ITEM_CLASS}
          checked={hasAllEndingStatuses}
          onSelect={(event) => event.preventDefault()}
          onCheckedChange={(checked) => {
            setStatusesWatched((prev) => {
              const next = new Set(prev);

              deadStatuses.forEach((s) =>
                checked ? next.add(s) : next.delete(s),
              );

              return next;
            });
          }}
        >
          Finished (any outcome)
        </DropdownMenuCheckboxItem>
        {deadStatuses.map(statusItem)}
        {permission === "granted" ? null : (
          <>
            <DropdownMenuSeparator />
            <p className="px-2 py-1.5 text-[11px] leading-snug text-muted-foreground">
              {permission === "denied"
                ? "Desktop notifications are blocked for this site. Allow them in your browser settings to be notified."
                : permission === "unsupported"
                  ? inDesktopApp()
                    ? "The Skyvern app can't show desktop notifications."
                    : "This browser cannot show desktop notifications."
                  : "Allow desktop notifications when your browser asks."}
            </p>
          </>
        )}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

export { WorkflowRunStatusAlert };
