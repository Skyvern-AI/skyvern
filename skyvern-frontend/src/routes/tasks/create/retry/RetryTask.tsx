import { useTaskQuery } from "../../detail/hooks/useTaskQuery";
import { CreateNewTaskForm } from "../CreateNewTaskForm";
import { useFirstParam } from "@/hooks/useFirstParam";
import { SECRET_HEADER_MASK } from "@/util/secretHeaders";

function RetryTask() {
  const taskId = useFirstParam("taskId", "runId");
  const { data: task, isLoading } = useTaskQuery({ id: taskId });

  if (isLoading) {
    return <div>Fetching task details...</div>;
  }

  if (!task) {
    return null;
  }

  const extraHttpHeaders = task.request.extra_http_headers;
  const hiddenHeaderNames = Object.entries(extraHttpHeaders ?? {})
    .filter(([, value]) => value === SECRET_HEADER_MASK)
    .map(([name]) => name);
  const visibleHeaders = extraHttpHeaders
    ? Object.fromEntries(
        Object.entries(extraHttpHeaders).filter(
          ([, value]) => value !== SECRET_HEADER_MASK,
        ),
      )
    : null;

  return (
    <div className="space-y-4">
      <header>
        <h1 className="text-3xl">Rerun Task</h1>
        {hiddenHeaderNames.length > 0 && (
          <p className="mt-2 text-sm text-slate-400">
            Hidden extra HTTP header values were removed:{" "}
            {hiddenHeaderNames.join(", ")}. Re-enter them under Advanced
            Settings before running.
          </p>
        )}
      </header>
      <CreateNewTaskForm
        initialValues={{
          url: task.request.url,
          navigationGoal: task.request.navigation_goal ?? null,
          navigationPayload:
            typeof task.request.navigation_payload === "string"
              ? task.request.navigation_payload
              : JSON.stringify(task.request.navigation_payload, null, 2),
          dataExtractionGoal: task.request.data_extraction_goal ?? null,
          extractedInformationSchema:
            typeof task.request.extracted_information_schema === "string"
              ? task.request.extracted_information_schema
              : JSON.stringify(
                  task.request.extracted_information_schema,
                  null,
                  2,
                ),
          webhookCallbackUrl: task.request.webhook_callback_url ?? null,
          totpIdentifier: task.request.totp_identifier ?? null,
          errorCodeMapping: task.request.error_code_mapping
            ? JSON.stringify(task.request.error_code_mapping, null, 2)
            : "",
          proxyLocation: task.request.proxy_location ?? null,
          includeActionHistoryInVerification:
            task.request.include_action_history_in_verification ?? false,
          maxScreenshotScrolls: task.request.max_screenshot_scrolls ?? null,
          extraHttpHeaders:
            visibleHeaders && Object.keys(visibleHeaders).length > 0
              ? JSON.stringify(visibleHeaders)
              : null,
          cdpAddress: task.request.browser_address ?? null,
        }}
      />
    </div>
  );
}

export { RetryTask };
