import { useEffect, useState } from "react";
import { useLocation } from "react-router-dom";
import {
  closeVerificationCodeAlert,
  useVerificationCodeAlert,
} from "@/hooks/useVerificationCodeAlert";
import {
  useVerificationRequests,
  type VerificationRequest,
} from "@/hooks/useVerificationRequests";

/**
 * Invisible component that fires toast / browser notification
 * for a single active 2FA request. The run's own pages, which have its id in
 * their address, show the banner instead of the toast.
 */
function VerificationCodeHandler({ req }: { req: VerificationRequest }) {
  const { pathname, search } = useLocation();
  const isOnRunPage = `${pathname}${search}`.includes(req.workflow_run_id);
  const notificationTag = `2fa-required-${req.workflow_run_id}`;
  useVerificationCodeAlert({
    isWaitingForCode: true,
    pollingStartedAt: req.verification_code_polling_started_at,
    label: `"${req.workflow_title}"`,
    notificationTag,
    navigateUrl: isOnRunPage
      ? undefined
      : `/runs/${req.workflow_run_id}/overview`,
  });
  useEffect(
    () => () => closeVerificationCodeAlert(notificationTag),
    [notificationTag],
  );
  return null;
}

/** A run that asks for a second code alerts a second time. */
function RunRequests({ req }: { req: VerificationRequest }) {
  const startedAt = req.verification_code_polling_started_at;
  const [alertedAt, setAlertedAt] = useState(startedAt);
  // The start moves back when the same wait gets shorter: that's no new request.
  if (startedAt > alertedAt) setAlertedAt(startedAt);
  return <VerificationCodeHandler key={alertedAt} req={req} />;
}

function GlobalNotificationListener() {
  const verificationRequests = useVerificationRequests();

  return (
    <>
      {verificationRequests.map((req) => (
        <RunRequests key={req.workflow_run_id} req={req} />
      ))}
    </>
  );
}

export { GlobalNotificationListener };
