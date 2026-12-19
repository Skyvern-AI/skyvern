import { useState } from "react";
import { OtpType, type OtpType as OtpTypeValue } from "@/api/types";

type PushTotpDraftDefaults = {
  identifier?: string | null;
  workflowRunId?: string | null;
  workflowId?: string | null;
  taskId?: string | null;
};

/** The typed values of PushTotpCodeForm. A parent that renders the form in two places holds one draft for both. */
function usePushTotpDraft(defaults: PushTotpDraftDefaults = {}) {
  const [identifier, setIdentifier] = useState(
    defaults.identifier?.trim() ?? "",
  );
  const [content, setContent] = useState("");
  const [workflowRunId, setWorkflowRunId] = useState(
    defaults.workflowRunId?.trim() ?? "",
  );
  const [workflowId, setWorkflowId] = useState(
    defaults.workflowId?.trim() ?? "",
  );
  const [taskId, setTaskId] = useState(defaults.taskId?.trim() ?? "");
  const [otpType, setOtpType] = useState<OtpTypeValue>(OtpType.Totp);
  const [advancedOpen, setAdvancedOpen] = useState(false);
  return {
    identifier,
    setIdentifier,
    content,
    setContent,
    workflowRunId,
    setWorkflowRunId,
    workflowId,
    setWorkflowId,
    taskId,
    setTaskId,
    otpType,
    setOtpType,
    advancedOpen,
    setAdvancedOpen,
  };
}

type PushTotpDraft = ReturnType<typeof usePushTotpDraft>;

export { usePushTotpDraft, type PushTotpDraft };
