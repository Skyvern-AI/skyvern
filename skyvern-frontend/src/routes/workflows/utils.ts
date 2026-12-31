import { useLocation } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { ProxyLocation } from "@/api/types";
import { getClient } from "@/api/AxiosClient";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import type { Parameter, WorkflowParameter } from "./types/workflowTypes";
import { REDACTED_SECRET, SCRUBBED_VALUE } from "./workflowRun/secretMarkers";

type Location = ReturnType<typeof useLocation>;

/**
 * Internal react-hook-form field name for the browser-type SETTING. Hyphens make it an invalid
 * workflow-parameter identifier, so it can never collide with a user parameter literally named
 * `browserType`. RHF stores names that aren't valid dotted paths as flat keys, so this reads/writes
 * as a single top-level field.
 */
export const RESERVED_BROWSER_TYPE_FIELD = "__skyvern-browser-type";

/**
 * Split the reserved internal browser-type setting out of the run-form values: returns the selected
 * setting (null = Default) and the remaining values (still carrying any user parameter literally
 * named `browserType`, whose value must reach the request `data` unchanged).
 */
export function extractBrowserTypeSetting(values: Record<string, unknown>): {
  browserType: string | null;
  rest: Record<string, unknown>;
} {
  const { [RESERVED_BROWSER_TYPE_FIELD]: browserTypeSetting, ...rest } = values;
  return {
    browserType:
      browserTypeSetting === undefined || browserTypeSetting === null
        ? null
        : (browserTypeSetting as string),
    rest,
  };
}

/**
 * An attached browser owns its engine: a live session (`browserSessionId`) or a remote CDP address
 * (`browserAddress`) is the browser for the run, so the backend rejects a run-level browser_type
 * alongside it. This is the single source of truth for suppressing the Browser Type selector and
 * omitting browser_type from the request. A browser PROFILE is not an attachment.
 */
export function browserTypeSelectionDisabled(attachment: {
  browserSessionId?: string | null;
  browserAddress?: string | null;
}): boolean {
  return Boolean(
    attachment.browserSessionId?.trim() || attachment.browserAddress?.trim(),
  );
}

export type BrowserTypeOption = {
  value: string;
  label: string;
};

/**
 * Whether the Browser Type selector should render at all. The options come from `/browser_types`,
 * which is `undefined` while loading or on error and `[]` if the backend returns nothing; in every
 * one of those states the control would degrade to a lone misleading `Default` item, so both the
 * workflow-settings and run-form selectors gate on a real non-empty option set instead.
 */
export function hasBrowserTypeOptions(
  options: Array<BrowserTypeOption> | undefined,
): options is Array<BrowserTypeOption> {
  return Array.isArray(options) && options.length > 0;
}

/**
 * Selectable browser engines, served by the backend `GET /browser_types` endpoint (the workflow/run
 * `BrowserType` domain source). Fetching them keeps the picker in sync with the backend without a
 * hand-maintained frontend option list — a newly supported backend type appears here automatically.
 */
export function useBrowserTypeOptionsQuery() {
  const credentialGetter = useCredentialGetter();

  return useQuery<Array<BrowserTypeOption>>({
    queryKey: ["browser-types"],
    queryFn: async () => {
      const client = await getClient(credentialGetter);
      return client
        .get<Array<BrowserTypeOption>>("/browser_types")
        .then((response) => response.data);
    },
    staleTime: 60 * 60 * 1000,
  });
}

/**
 * The rerun/retry navigation-state fragment carrying the executed run's browser_type — shared by
 * every Rerun/Retry caller (the studio callers via getRerunNavigationState, and the run-overview
 * recovery-guidance Retry) so the destination run form preselects what actually ran. Included only
 * when the source exposes the property, so an older backend / legacy fixture without it keeps the
 * prior navigation-state shape; the current backend always emits persisted browser_type, so a real
 * rerun carries it and an Edge override wins over the workflow default.
 */
export function rerunBrowserTypeState(source: {
  browser_type?: string | null;
}): { browserType?: string | null } {
  return "browser_type" in source
    ? { browserType: source.browser_type ?? null }
    : {};
}

type RerunNavigationSource = {
  parameters?: Record<string, unknown> | null;
  proxy_location?: ProxyLocation | null;
  webhook_callback_url?: string | null;
  max_screenshot_scrolls?: number | null;
  run_with?: string | null;
  browser_profile_id?: string | null;
  browser_type?: string | null;
  outputs?: Record<string, unknown> | null;
};

/**
 * Resolve the browser-type a rerun/retry form should preselect. Contract: a run-level
 * browser_type of `null` means INHERIT the workflow setting — only workflow+run both null yields
 * dynamic routing, and there is no "force system default" sentinel. So a non-null executed-run value
 * wins, but a `null` OR absent rerun value falls back to the workflow's CURRENT browser_type. A source
 * run that ran with null, after the workflow later changed to Chrome, must rerun as Chrome — matching
 * how the backend resolves an omitted/null run value against the workflow default.
 */
export function resolveInitialBrowserType(
  locationState: unknown,
  workflowBrowserType?: string | null,
): string | null {
  if (
    locationState !== null &&
    typeof locationState === "object" &&
    "browserType" in locationState
  ) {
    const stateBrowserType = (locationState as { browserType?: string | null })
      .browserType;
    if (stateBrowserType != null) {
      return stateBrowserType;
    }
  }
  return workflowBrowserType ?? null;
}

function holdsUnknownSend(value: unknown): boolean {
  if (Array.isArray(value)) return value.some(holdsUnknownSend);
  if (value === null || typeof value !== "object") return false;
  const record = value as Record<string, unknown>;
  return (
    ((record.transport === "gmail" || record.transport === "outlook") &&
      record.outcome === "unknown") ||
    Object.values(record).some(holdsUnknownSend)
  );
}

/** The steps whose output, at any depth (a loop's earlier iterations included), holds a send whose outcome is unknown. */
export function unknownSendSteps(
  outputs: Record<string, unknown> | null | undefined,
): string[] {
  return Object.entries(outputs ?? {})
    .filter(([, value]) => holdsUnknownSend(value))
    .map(([key]) => key.replace(/_output$/, ""));
}

export function getUnknownSendSteps(locationState: unknown): string[] {
  if (locationState === null || typeof locationState !== "object") return [];
  const steps = (locationState as { unknownSendSteps?: unknown })
    .unknownSendSteps;
  return Array.isArray(steps)
    ? steps.filter((step): step is string => typeof step === "string")
    : [];
}

export function getRerunNavigationState(workflowRun: RerunNavigationSource) {
  const unknownSends = unknownSendSteps(workflowRun.outputs);
  return {
    data: workflowRun.parameters ?? {},
    proxyLocation: workflowRun.proxy_location ?? ProxyLocation.Residential,
    webhookCallbackUrl: workflowRun.webhook_callback_url ?? "",
    maxScreenshotScrolls: workflowRun.max_screenshot_scrolls ?? null,
    runWith: workflowRun.run_with ?? "agent",
    browserProfileId: workflowRun.browser_profile_id ?? null,
    ...rerunBrowserTypeState(workflowRun),
    ...(unknownSends.length > 0 && { unknownSendSteps: unknownSends }),
  };
}

/**
 * Keep JSON workflow parameters as editable strings in react-hook-form state.
 * Parsed arrays/objects from API re-runs are stringified so CodeEditor state
 * matches what the user sees (SKY-10854).
 */
export function normalizeJsonParameterFormValue(value: unknown): unknown {
  if (value === null || value === undefined) {
    return null;
  }
  if (typeof value === "string") {
    return value;
  }
  return JSON.stringify(value, null, 2);
}

/**
 * Parse a JSON workflow parameter for the run API. Only string values are
 * passed through JSON.parse — already-parsed arrays/objects are returned as-is.
 * Single-item arrays must not go through JSON.parse(Array) which coerces to a
 * bare scalar (SKY-10854).
 */
export function parseJsonWorkflowParameterValue(value: unknown): unknown {
  if (value === null || value === undefined) {
    return value;
  }
  if (typeof value !== "string") {
    return value;
  }
  const trimmed = value.trim();
  if (trimmed === "") {
    return value;
  }
  try {
    return JSON.parse(trimmed);
  } catch {
    return value;
  }
}

/**
 * Validate JSON workflow parameter form values. `null` is valid JSON and is the
 * default for params without a saved default; only empty/unparseable input fails.
 */
export function validateJsonWorkflowParameterValue(
  value: unknown,
): true | string {
  if (value === null || value === undefined) {
    return true;
  }
  if (typeof value !== "string") {
    return true;
  }
  const trimmed = value.trim();
  if (trimmed === "") {
    return "This field is required";
  }
  try {
    JSON.parse(trimmed);
    return true;
  } catch {
    return "Invalid JSON";
  }
}

// The server's words in place of an input's value: a form neither shows them nor sends them back.
function isPlaceholder(value: unknown): boolean {
  return value === SCRUBBED_VALUE || value === REDACTED_SECRET;
}

function normalizeWorkflowParameterFormValue(
  parameter: WorkflowParameter,
  value: unknown,
): unknown {
  // The run API returns a placeholder for a secret input, so a rerun asks for the value again.
  if (parameter.sensitivity === "secret") {
    return getDefaultFormValueForParameter(parameter);
  }
  // Retention removed this input, or it was secret in the version that ran: the form starts as it does for a new run.
  if (isPlaceholder(value)) {
    return getNewRunFormValueForParameter(parameter);
  }
  if (parameter.workflow_parameter_type === "json") {
    return normalizeJsonParameterFormValue(value);
  }
  return value;
}

const getDefaultFormValueForParameter = (
  parameter: WorkflowParameter,
): unknown => {
  const hasDefaultValue =
    parameter.default_value !== null && parameter.default_value !== undefined;
  if (!hasDefaultValue) {
    return undefined;
  }
  if (parameter.workflow_parameter_type === "json") {
    if (typeof parameter.default_value === "string") {
      return parameter.default_value;
    }
    return JSON.stringify(parameter.default_value, null, 2);
  }
  if (parameter.workflow_parameter_type === "boolean") {
    return (
      parameter.default_value === "true" || parameter.default_value === true
    );
  }
  return parameter.default_value;
};

const getNewRunFormValueForParameter = (
  parameter: WorkflowParameter,
): unknown => {
  const defaultValue = getDefaultFormValueForParameter(parameter);
  if (defaultValue !== undefined) {
    return defaultValue;
  }
  return parameter.workflow_parameter_type === "string" ? "" : null;
};

const getDefaultsFromWorkflowParameters = (
  workflowParameters: WorkflowParameter[],
): Record<string, unknown> => {
  return workflowParameters.reduce(
    (acc, parameter) => {
      acc[parameter.key] = getNewRunFormValueForParameter(parameter);
      return acc;
    },
    {} as Record<string, unknown>,
  );
};

export const getInitialValues = (
  location: Location,
  workflowParameters: WorkflowParameter[],
  lastRunValues?: Record<string, unknown> | null,
): Record<string, unknown> => {
  if (location.state?.data) {
    const raw = {
      ...(location.state.data as Record<string, unknown>),
    };
    for (const parameter of workflowParameters) {
      if (Object.prototype.hasOwnProperty.call(raw, parameter.key)) {
        raw[parameter.key] = normalizeWorkflowParameterFormValue(
          parameter,
          raw[parameter.key],
        );
      }
    }
    // The server refuses "[removed]" for a login that is no longer an input of the agent.
    return Object.fromEntries(
      Object.entries(raw).filter(([, value]) => !isPlaceholder(value)),
    );
  }

  const defaults = getDefaultsFromWorkflowParameters(workflowParameters);

  if (!lastRunValues) {
    return defaults;
  }

  return workflowParameters.reduce<Record<string, unknown>>(
    (acc, parameter) => {
      acc[parameter.key] = Object.prototype.hasOwnProperty.call(
        lastRunValues,
        parameter.key,
      )
        ? normalizeWorkflowParameterFormValue(
            parameter,
            lastRunValues[parameter.key],
          )
        : defaults[parameter.key];
      return acc;
    },
    {},
  );
};

/**
 * Returns run parameter entries ordered by the workflow definition's parameter array,
 * each paired with its matched workflow-parameter definition (undefined when absent).
 * Falls back to Object.entries() ordering if no definition is available.
 */
export function getOrderedRunParameters(
  definitionParameters: Array<Parameter> | undefined,
  runParameters: Record<string, unknown>,
): Array<[string, unknown, WorkflowParameter?]> {
  const workflowDefs = (definitionParameters ?? []).filter(
    (p): p is WorkflowParameter => p.parameter_type === "workflow",
  );
  const defByKey = new Map(workflowDefs.map((p) => [p.key, p] as const));
  const attach = (
    key: string,
    value: unknown,
  ): [string, unknown, WorkflowParameter?] => [key, value, defByKey.get(key)];

  if (!definitionParameters) {
    return Object.entries(runParameters).map(([key, value]) =>
      attach(key, value),
    );
  }

  const orderedKeys = workflowDefs.map((p) => p.key);
  const seenKeys = new Set(orderedKeys);

  const ordered: Array<[string, unknown, WorkflowParameter?]> = orderedKeys
    .filter((key) => key in runParameters)
    .map((key) => attach(key, runParameters[key]));

  // Append any run parameters not in the definition (backward compat)
  for (const [key, value] of Object.entries(runParameters)) {
    if (!seenKeys.has(key)) {
      ordered.push(attach(key, value));
    }
  }

  return ordered;
}
