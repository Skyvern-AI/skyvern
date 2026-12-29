import { Link } from "react-router-dom";
import type { AccountToReconnect } from "@/api/types";
import { ToastAction } from "@/components/ui/toast";
import { toast } from "@/components/ui/use-toast";
import { failureCause } from "@/routes/workflows/workflowRun/failureReasonFormat";
import {
  MailboxReconnectButton,
  MailboxReconnectDescription,
  MailboxReconnectTitle,
} from "./MailboxReconnect";

let closeReconnect: (() => void) | undefined;
let closeFailed: (() => void) | undefined;

export function closeMailboxReconnectToast() {
  closeReconnect?.();
  closeReconnect = undefined;
}

export function closeLoginTestToast() {
  closeMailboxReconnectToast();
  closeFailed?.();
  closeFailed = undefined;
}

export function showMailboxReconnectToast(
  account: AccountToReconnect,
  restartTest: () => void,
) {
  const { dismiss } = toast({
    title: <MailboxReconnectTitle account={account} />,
    description: <MailboxReconnectDescription account={account} />,
    action: (
      <MailboxReconnectButton
        account={account}
        inToast
        onConnected={() => {
          closeMailboxReconnectToast();
          restartTest();
        }}
      />
    ),
    variant: "destructive",
    duration: Infinity,
  });
  closeReconnect = dismiss;
}

export function showLoginTestFailedToast({
  title,
  reason,
  workflowRunId,
}: {
  title: string;
  reason: string;
  workflowRunId: string;
}) {
  const { dismiss } = toast({
    title,
    description: (
      <p className="max-h-[50dvh] overflow-y-auto whitespace-pre-line">
        {failureCause(reason)}
      </p>
    ),
    action: (
      <ToastAction altText="View login test" asChild>
        <Link to={`/runs/${workflowRunId}/overview`}>View login test</Link>
      </ToastAction>
    ),
    className: "flex-col items-start gap-3 space-x-0 [overflow-wrap:anywhere]",
    variant: "destructive",
    duration: Infinity,
  });
  closeFailed = dismiss;
}
