import { useState, useEffect, useRef, createElement } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { toast } from "@/components/ui/use-toast";
import { VerificationToastContent } from "@/components/VerificationToast";

/** How long (minutes) before we consider the 2FA request timed out */
const VERIFICATION_TIMEOUT_MINS = 15;
/** Seconds remaining at which the countdown turns "critical" (red) */
const CRITICAL_TIME_THRESHOLD_SEC = 60;
/** How long the in-app toast stays visible (ms) */
const TOAST_AUTO_DISMISS_MS = 15_000;
/** Timer tick interval (ms) */
const TIMER_TICK_MS = 1_000;

type OpenAlert = {
  toastShown: boolean;
  browserNotification?: Notification;
};

// The waits that were alerted to, by notification tag. Module-level, so that a
// second page that mounts the hook during the same wait doesn't alert again.
const openAlerts = new Map<string, OpenAlert>();

/** For a person who is about to enter the code: no more alerts to this wait. */
function muteVerificationCodeAlert(notificationTag: string) {
  const alert = openAlerts.get(notificationTag);
  if (!alert) return;
  alert.toastShown = true;
  alert.browserNotification?.close();
}

function closeVerificationCodeAlert(notificationTag: string) {
  muteVerificationCodeAlert(notificationTag);
  openAlerts.delete(notificationTag);
}

type UseVerificationCodeAlertOptions = {
  isWaitingForCode: boolean;
  pollingStartedAt: string | null | undefined;
  label: string;
  notificationTag: string;
  /** Where the toast leads. Without it there is none: the banner is on the page. */
  navigateUrl?: string;
};

type UseVerificationCodeAlertReturn = {
  timeRemaining: number | null;
  isTimeCritical: boolean;
  isTimedOut: boolean;
};

function useVerificationCodeAlert({
  isWaitingForCode,
  pollingStartedAt,
  label,
  notificationTag,
  navigateUrl,
}: UseVerificationCodeAlertOptions): UseVerificationCodeAlertReturn {
  const [timeRemaining, setTimeRemaining] = useState<number | null>(null);
  const sawWaitRef = useRef(false);
  const queryClient = useQueryClient();

  // Countdown timer — reset when waiting state changes
  useEffect(() => {
    if (!isWaitingForCode || !pollingStartedAt) {
      setTimeRemaining(null);
      return;
    }

    // Normalize to UTC: backend sends ISO 8601 without timezone suffix
    // (e.g., "2026-02-21T12:00:00.000000" from Python's datetime.utcnow().isoformat())
    // JavaScript interprets timestamps without "Z" as local time, causing incorrect calculations
    let normalizedTimestamp = pollingStartedAt;
    if (
      !pollingStartedAt.endsWith("Z") &&
      !pollingStartedAt.includes("+") &&
      !pollingStartedAt.includes("-", 10)
    ) {
      normalizedTimestamp = pollingStartedAt + "Z";
    }
    const startTime = new Date(normalizedTimestamp).getTime();
    const timeoutMs = VERIFICATION_TIMEOUT_MINS * 60 * TIMER_TICK_MS;

    const updateTimer = () => {
      const now = Date.now();
      const elapsed = now - startTime;
      const remaining = Math.max(0, Math.ceil((timeoutMs - elapsed) / 1000));
      setTimeRemaining(remaining);
    };

    updateTimer();
    const interval = setInterval(updateTimer, TIMER_TICK_MS);
    return () => clearInterval(interval);
  }, [isWaitingForCode, pollingStartedAt]);

  // OS-level browser notification (fires once per waiting transition)
  useEffect(() => {
    if (!isWaitingForCode) {
      // A page can open with an older copy of the run, from before the wait:
      // only one that saw the wait takes its alert back.
      if (sawWaitRef.current) {
        closeVerificationCodeAlert(notificationTag);
        // Else the next page would still alert to the wait that is over.
        queryClient.invalidateQueries({ queryKey: ["verificationRequests"] });
      }
      sawWaitRef.current = false;
      return;
    }
    sawWaitRef.current = true;
    if (openAlerts.has(notificationTag)) return;

    const alert: OpenAlert = { toastShown: false };
    openAlerts.set(notificationTag, alert);
    if (typeof Notification !== "undefined") {
      if (Notification.permission === "default") {
        Notification.requestPermission();
      }
      if (Notification.permission === "granted") {
        try {
          const notification = new Notification("2FA Code Required", {
            body: `${label} is waiting for a login code.`,
            icon: "/favicon.png",
            tag: notificationTag,
            requireInteraction: true,
          });
          notification.onclick = () => {
            window.focus();
            notification.close();
          };
          alert.browserNotification = notification;
        } catch (e) {
          console.error("Failed to create notification:", e);
        }
      }
    }
  }, [isWaitingForCode, label, notificationTag, queryClient]);

  // In-app toast, once per wait — uses VerificationToastContent for clean JSX rendering
  useEffect(() => {
    const alert = openAlerts.get(notificationTag);
    if (!isWaitingForCode || !navigateUrl || !alert || alert.toastShown) return;
    alert.toastShown = true;
    const { dismiss } = toast({
      variant: "default",
      className: "border-warning/50",
      duration: TOAST_AUTO_DISMISS_MS,
      description: createElement(VerificationToastContent, {
        label,
        navigateUrl,
      }),
    });
    return dismiss;
  }, [isWaitingForCode, label, notificationTag, navigateUrl]);

  const isTimeCritical =
    timeRemaining !== null && timeRemaining <= CRITICAL_TIME_THRESHOLD_SEC;
  const isTimedOut = timeRemaining !== null && timeRemaining <= 0;

  return { timeRemaining, isTimeCritical, isTimedOut };
}

export {
  closeVerificationCodeAlert,
  muteVerificationCodeAlert,
  useVerificationCodeAlert,
};
export type { UseVerificationCodeAlertOptions, UseVerificationCodeAlertReturn };
