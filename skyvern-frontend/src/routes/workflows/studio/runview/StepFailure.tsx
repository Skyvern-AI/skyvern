import type { Status } from "@/api/types";

import { StatusDot } from "../../workflowRun/StatusDot";

export function StepFailure({
  status,
  reason,
  detail,
}: {
  status: Status | null;
  reason: string;
  detail?: string | null;
}) {
  const rest = detail?.startsWith(reason)
    ? detail.slice(reason.length).replace(/^[.!?:]?\s*/, "")
    : detail;
  return (
    <div className="shrink-0 space-y-3">
      <div className="flex items-start gap-2 text-xl font-semibold">
        <span className="mt-1 shrink-0 [&_svg]:size-5">
          <StatusDot status={status} isFinalized />
        </span>
        <h2 className="min-w-0 text-balance break-words">{reason}</h2>
      </div>
      {rest ? (
        <p className="whitespace-pre-wrap break-words text-sm text-muted-foreground">
          {rest}
        </p>
      ) : null}
    </div>
  );
}
