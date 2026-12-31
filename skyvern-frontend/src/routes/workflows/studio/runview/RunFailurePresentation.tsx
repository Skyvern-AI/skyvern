import type { AccountRefusal } from "../../workflowRun/accountRefusal";
import { useAccountOrganization } from "@/components/google-account/useAccountSharing";
import {
  type ReactNode,
  useId,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { Link } from "react-router-dom";
import { cn } from "@/util/utils";
import { MagicWandIcon, ReloadIcon } from "@radix-ui/react-icons";

import type {
  MailboxProvider,
  WorkflowRunStatusApiResponseWithWorkflow,
} from "@/api/types";
import { runIsRetryWaiting } from "@/routes/workflows/workflowRun/runRetryState";
import { Button } from "@/components/ui/button";

import { type RunErrorCode } from "../runProjections";
// Reconnect or Fix leads when it is offered; Retry is the primary only when it stands alone.
export function FailureRecoveryActions({
  reconnectProvider,
  secondaryRetry = false,
  onFix,
  onRetry,
}: {
  reconnectProvider: MailboxProvider | null;
  secondaryRetry?: boolean;
  onFix?: () => void;
  onRetry?: () => void;
}) {
  if (!reconnectProvider && !onFix && !onRetry) {
    return null;
  }
  return (
    <>
      {reconnectProvider ? (
        <Button size="sm" asChild>
          <Link
            to="/integrations"
            state={{ connectedIntegrationId: reconnectProvider }}
          >
            {reconnectProvider === "gmail"
              ? "Reconnect Gmail"
              : "Reconnect Outlook"}
          </Link>
        </Button>
      ) : null}
      {onFix ? (
        <Button size="sm" onClick={onFix}>
          <MagicWandIcon className="mr-1.5 h-3.5 w-3.5" aria-hidden="true" />
          Fix with Ember
        </Button>
      ) : null}
      {onRetry ? (
        <Button
          size="sm"
          variant={
            reconnectProvider || secondaryRetry || onFix
              ? "secondary"
              : "default"
          }
          onClick={onRetry}
        >
          <ReloadIcon className="mr-1.5 h-3.5 w-3.5" aria-hidden="true" />
          Retry
        </Button>
      ) : null}
    </>
  );
}

export function FailureTips({ tips }: { tips: Array<string> }) {
  return (
    <>
      {tips.map((tip) => (
        <span
          key={tip}
          className="basis-full text-[11px] italic text-muted-foreground max-md:text-[13px]"
        >
          {tip}
        </span>
      ))}
    </>
  );
}

function RefusalBox({
  refusal,
  onChoose,
}: {
  refusal: AccountRefusal;
  onChoose?: () => void;
}) {
  const { organizationName } = useAccountOrganization();
  return (
    <div
      className="ph-no-capture rounded-lg border border-destructive/30 bg-destructive/5 p-4 text-sm [overflow-wrap:anywhere]"
      data-private
    >
      <p className="text-[15px] font-semibold">{refusal.title}</p>
      <p className="mt-2 text-muted-foreground">{refusal.cause}</p>
      <div className="mt-4 flex items-center justify-between gap-4 border-t border-destructive/20 pt-4 max-md:flex-col max-md:items-start">
        <p>
          <span className="font-semibold">Fix:</span>{" "}
          {refusal.fix.replace("your organization", () => organizationName)}
        </p>
        {onChoose && (
          <Button size="sm" className="shrink-0 max-md:h-11" onClick={onChoose}>
            Choose account
          </Button>
        )}
      </div>
    </div>
  );
}

const MAX_FAILURE_LINE_ERROR_CODES = 3;

// Codes stay verbatim because customers match on them; the full reason rides
// the headline's title.
export function RunFailureLine({
  refusal,
  onChooseAccount,
  workflowRun,
  errorCodes,
  headline,
  detail,
  tips,
  children,
}: {
  refusal?: AccountRefusal | null;
  onChooseAccount?: () => void;
  workflowRun?: WorkflowRunStatusApiResponseWithWorkflow;
  errorCodes: Array<RunErrorCode>;
  // Null while the big pane states the reason.
  headline: string | null;
  detail: string | null;
  tips: Array<string>;
  children: ReactNode;
}) {
  const headlineRef = useRef<HTMLParagraphElement>(null);
  const headlineId = useId();
  const runKey = workflowRun?.workflow_run_id ?? "";
  // Keyed by run id so opening another run starts collapsed again.
  const [expandedRunKey, setExpandedRunKey] = useState<string | null>(null);
  const expanded = expandedRunKey === runKey;
  const [overflows, setOverflows] = useState(false);
  const retryWaiting = workflowRun ? runIsRetryWaiting(workflowRun) : false;

  // Only measurable while clamped; once expanded the toggle stays so it can collapse.
  useLayoutEffect(() => {
    const element = headlineRef.current;
    if (!element || expanded) {
      return;
    }
    const measure = () =>
      setOverflows(element.scrollHeight > element.clientHeight);
    measure();
    if (typeof ResizeObserver === "undefined") {
      return;
    }
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, [headline, expanded, retryWaiting]);

  if (retryWaiting) {
    return (
      <div className="shrink-0 text-xs text-muted-foreground">
        Retry pending. Skyvern will run this workflow again.
      </div>
    );
  }
  const shownCodes = errorCodes.slice(0, MAX_FAILURE_LINE_ERROR_CODES);
  const hiddenCodes = errorCodes.length - shownCodes.length;
  return (
    <div data-testid="run-failure-line" className="flex flex-col gap-1.5">
      {refusal ? (
        <RefusalBox refusal={refusal} onChoose={onChooseAccount} />
      ) : headline ? (
        <div className="flex flex-col items-start gap-0.5">
          <p
            ref={headlineRef}
            id={headlineId}
            tabIndex={expanded ? 0 : undefined}
            className={cn(
              "text-sm text-foreground",
              expanded
                ? "max-h-40 w-full overflow-y-auto focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                : "line-clamp-2",
            )}
            title={detail ?? undefined}
          >
            {headline}
          </p>
          {overflows || expanded ? (
            <button
              type="button"
              aria-expanded={expanded}
              aria-controls={headlineId}
              onClick={() => setExpandedRunKey(expanded ? null : runKey)}
              className="rounded-sm text-xs text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background"
            >
              {expanded ? "Show less" : "Show more"}
            </button>
          ) : null}
        </div>
      ) : null}
      {shownCodes.length > 0 ? (
        <div className="flex flex-wrap items-center gap-x-2 text-xs text-muted-foreground">
          {shownCodes.map((entry) => (
            <code
              key={entry.code}
              title={entry.message ?? undefined}
              className="font-mono"
            >
              {entry.code}
            </code>
          ))}
          {hiddenCodes > 0 ? (
            <span title="Outputs → Errors lists every error code for this run.">
              +{hiddenCodes} more
            </span>
          ) : null}
        </div>
      ) : null}
      <FailureTips tips={tips} />
      <div className="flex flex-wrap items-center gap-2 pt-1.5 empty:hidden">
        {children}
      </div>
    </div>
  );
}

// Neutral, not a failure banner: the run's status stays completed and is not retitled.
export function ContinuedFailuresLine({
  count,
  firstLabel,
  onJump,
}: {
  count: number;
  firstLabel: string | null;
  onJump: () => void;
}) {
  return (
    <div
      data-testid="run-continued-failures-line"
      className="flex shrink-0 flex-wrap items-center gap-x-2 gap-y-1.5 text-xs text-muted-foreground"
    >
      <span>
        Completed. {count} block {count === 1 ? "run" : "runs"} failed and the
        run continued past {count === 1 ? "it" : "them"}.
      </span>
      <button
        type="button"
        onClick={onJump}
        className="shrink-0 font-medium text-foreground underline-offset-2 hover:underline focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
      >
        {firstLabel ? `Show ${firstLabel}` : "Show the first failed block"}
      </button>
    </div>
  );
}
