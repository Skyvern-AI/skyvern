// Gates the anomaly alert feed on /analytics; the backend /analytics/anomalies
// route enforces the same flag server-side.
export const ANALYTICS_ANOMALY_DETECTION_FLAG = "ANALYTICS_ANOMALY_DETECTION";

/**
 * Gates the workflow editor onboarding tour and A/B experiment.
 * When disabled, users skip the tour and experiment routing entirely.
 *
 * Ramp plan (see rolloutConfig.ts for structured constants):
 *   0%   - ship day
 *   10%  - hold 1 day, gate check
 *   50%  - hold 3 days, gate check
 *   100% - GA
 *
 * PostHog type: multivariate string flag. Control / not-enrolled reads as no
 * variant; enabled arms are "template-first" | "copilot-first". Onboarding
 * surfaces gate on a resolved variant (isABVariant), so 0% or rollback hides them.
 */
export const EDITOR_ONBOARDING_TOUR_FLAG = "EDITOR_ONBOARDING_TOUR";
export const WORKFLOW_TAGGING_FLAG = "WORKFLOW_TAGGING";

// Server-evaluated per org; the variant is the agent block's model, so any variant reads as on.
export const AGENT_BLOCK_FLAG = "AGENT_BLOCK_LLM_NAME";
export const AGENT_STEP_DATA_FLOW_FLAG = "AGENT_STEP_DATA_FLOW_EDITOR";

// Gates the login-block fallback-credential editor. Off ⇒ the fallback config is hidden, because
// automatic retries only run for orgs in the CREDENTIAL_FALLBACK_RETRY rollout (backend gate), so
// showing the editor to other orgs would promise a retry that never fires. Server-evaluated via
// /customer (see FeatureFlagProvider), keyed on organization_id like the backend gate.
export const CREDENTIAL_FALLBACK_RETRY_FLAG = "CREDENTIAL_FALLBACK_RETRY";

// Server-evaluated per org, as the workflow save check evaluates it: on ⇒ the org may not pick skyvern-1.0 or
// skyvern-2.0, so the editor stops offering them and a new workflow drops those picks before it is created.
export const DISABLE_LEGACY_ENGINES_FLAG = "DISABLE_LEGACY_ENGINES";

export const ONBOARDING_PROGRESS_FLAG = "onboarding_progress_v1";

export const ONBOARDING_TRACK_FLAG = "onboarding_track_v1";

// Gates the second-agent track row and retires the standalone credit card.
export const ONBOARDING_TRACK_SECOND_AGENT_FLAG =
  "onboarding_track_second_agent_v1";

// A/B experiment: on for allow-listed organizations (organization_id person property), off otherwise.
export const NEW_ONBOARDING_EXPERIENCE_FLAG = "new_onboarding_experience";

export const BROWSER_SESSION_PREWARM_FLAG = "BROWSER_SESSION_PREWARM";

// Opt-in (0% base rollout) preview for the workflow Doc view.
export const WORKFLOW_DOC_EDITOR_FLAG = "WORKFLOW_DOC_EDITOR";

// Adding screenshots in the Doc. Beyond the pilot it waits for their storage lifecycle and cross-organization copy.
export const WORKFLOW_DOC_IMAGES_FLAG = "WORKFLOW_DOC_IMAGES";

export const WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG =
  "WORKFLOW_INTEGRATION_UPDATES_ENABLED";

// Server-evaluated per org, as the desktop machine routes evaluate it: off ⇒ no Machines page, Run on picker or Computer
// assist, and the API refuses the desktop machine routes.
export const DESKTOP_MACHINES_FLAG = "DESKTOP_MACHINES";

// The server checks this flag per org. When it's off, the app hides Employees
// and the API returns 404 for employee routes.
export const AI_EMPLOYEES_FLAG = "AI_EMPLOYEES";
