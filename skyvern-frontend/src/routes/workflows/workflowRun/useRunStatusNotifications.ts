import { useEffect } from "react";

import {
  type Status as WorkflowRunStatus,
  type WorkflowRunRetryFields,
} from "@/api/types";

import { runIsRetryWaiting } from "./runRetryState";

export type PermissionState = NotificationPermission | "unsupported";

// Insecure contexts and some mobile browsers ship no Notification constructor
// at all, so every read goes through here rather than touching the global.
export function readNotificationPermission(): PermissionState {
  return typeof window !== "undefined" && "Notification" in window
    ? Notification.permission
    : "unsupported";
}

export type WatchedRunStatuses = ReadonlySet<string>;

/**
 * Plays the sound and shows the desktop notification when the run reaches a
 * watched status. Mounted apart from the Notify menu so the watch outlives it.
 */
export function useRunStatusNotifications({
  run,
  title,
  watched,
}: {
  run: { status: WorkflowRunStatus } & WorkflowRunRetryFields;
  title?: string;
  watched: WatchedRunStatuses;
}) {
  const { status, retry_pending } = run;
  useEffect(() => {
    if (runIsRetryWaiting(run)) return;

    if (readNotificationPermission() !== "granted") {
      return;
    }

    if (!watched.has(status)) {
      return;
    }

    const audio = new Audio("/dragon-cry.mp3");
    audio.play().catch((error) => {
      console.error("Failed to play notification sound:", error);
    });

    try {
      const notification = new Notification(
        `Agent Run Status Change: ${status}`,
        {
          body: `The agent run "${title ?? "unknown"}" has changed to status: ${status}`,
          icon: "/favicon.png",
          tag: `workflow-${title ?? "unknown"}-${status}`,
          requireInteraction: false,
        },
      );

      notification.onclick = () => {
        window.focus();
        notification.close();
      };
    } catch (error) {
      console.error("Failed to create notification:", error);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [status, retry_pending]);
}
