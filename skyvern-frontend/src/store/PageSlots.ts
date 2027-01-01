import type { CredentialGetter } from "@/api/AxiosClient";
import type { RowActionItem } from "@/components/RowActions";
import type { WorkflowRunStatusApiResponseWithWorkflow } from "@/api/types";
import type { CreatedTrigger } from "@/routes/workflows/ember/narrativeState";
import type { NextStep } from "@/routes/workflows/ember/nextStep";
import type { WorkflowReliability } from "@/routes/workflows/types/reliabilityTypes";
import { createContext, useContext, type ReactNode } from "react";
import type { WorkflowApiResponse } from "@/routes/workflows/types/workflowTypes";

export type WorkflowAnalyticsPanelProps = {
  workflowPermanentId: string;
  workflow?: WorkflowApiResponse;
  workflowIsLoading?: boolean;
};
export type WorkflowTriggersPanelProps = Readonly<{
  workflowPermanentId: string;
  // Opens this trigger's detail with its on switch highlighted.
  focusTriggerId?: string;
  // Changes on every request to focus, so asking again for the same trigger reopens it.
  focusRequest?: number;
}>;
export type WorkflowDocStartsWhenProps = Readonly<{
  workflowPermanentId: string;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  // Renders the trigger chips inside the caller's row instead of the Starts when section.
  // openMenu is a no-op while `loading`; the row shows a busy state instead.
  asRow?: (row: {
    chips: ReactNode;
    openMenu: () => void;
    loading: boolean;
  }) => ReactNode;
}>;
export type WorkflowInputFields = Readonly<{
  inputKey: string;
  logo?: string;
  fields: ReadonlyArray<
    Readonly<{ label: string; path: string; example: string | null }>
  >;
}>;
export type AgentStartsBadgeProps = Readonly<{ workflowPermanentId: string }>;
export type TriggerCreatedCardSlotProps = Readonly<{
  trigger: CreatedTrigger;
  onOpen?: () => void;
}>;
// One way to start the agent in Ember's next-step card.
export type NextStepWayProps = Readonly<{
  workflowPermanentId: string;
  // The button of the way that the person named, for example "Fetch it every month"; null for a way they did not name.
  mainLabel: string | null;
  step: NextStep;
  // The test run that worked, with the saved agent as it is now.
  run: WorkflowRunStatusApiResponseWithWorkflow;
  // The person pressed the way's first button.
  onChosen: () => void;
}>;
export type WorkflowRunMilestoneCardProps = Readonly<{
  workflowRunId: string;
  hasLoginInput?: boolean;
  rerun?: Readonly<{ to: string; state?: unknown }>;
  // Draw nothing, but stay mounted: what the card does on mount must not depend on the open tab.
  hidden?: boolean;
}>;

export type EmberSkillPickerArgs = Readonly<{
  workflowPermanentId: string | null;
  inputValue: string;
  // Picks the skill for the next message and clears the "/" text from the composer.
  onPick: (name: string) => void;
}>;
export type EmberSkillPicker = Readonly<{
  // The composer may invite "/" for skills.
  available: boolean;
  // True when the open list took the key.
  onKeyDown: (event: React.KeyboardEvent<HTMLTextAreaElement>) => boolean;
  list: React.ReactNode;
  // ARIA wiring for the composer textarea while the list belongs to it.
  inputProps: React.TextareaHTMLAttributes<HTMLTextAreaElement>;
}>;
export type EmberSkillSavedCardProps = Readonly<{
  name: string;
  // The version Ember's save replaced; null when the save created the skill.
  previousVersion: number | null;
  // The version Ember's save wrote.
  savedVersion: number;
  // The agent a save for one agent was for; null for an organization skill.
  workflowPermanentId: string | null;
}>;

export type FirstRunWaitCardProps = Readonly<{
  phase: "run_provisioning" | "debug_browser_warming";
}>;

export type CredentialConsistentIpSlotProps = Readonly<{
  credentialId: string;
  proxySessionId: string;
  rotationPending: boolean;
  disabled: boolean;
  onRotate: () => void;
}>;

export type PowerBICredentialSelectorProps = Readonly<{
  nodeId?: string;
  // "nango" is a retired kind of account: a step saved with one asks for a new account.
  credentialSource: "native" | "nango";
  connectionId: string;
  disabled: boolean;
  onChange: (id: string) => void;
}>;

export type PermissionCapability = Readonly<{
  capability: string;
  allowed: boolean;
  reason: "role";
}>;

export type PermissionsResponse = Readonly<{
  organization_id: string;
  user_id: string | null;
  auth_kind: string | null;
  org_role: string | null;
  role: "admin" | "member" | "billing_admin" | null;
  capabilities: ReadonlyArray<PermissionCapability>;
  // When the organization enforces app roles, effective_role overrides the Clerk role above.
  rbac?: Readonly<{ enforce: boolean; effective_role: string | null }>;
}>;

export type PermissionsState =
  | Readonly<{
      status: "unavailable";
      data?: undefined;
      personalWorkspaceOwner?: true;
      // The backend has no /auth/capabilities route, so it predates RBAC and enforces nothing.
      endpointMissing?: true;
    }>
  | Readonly<{ status: "loading"; data?: undefined }>
  | Readonly<{ status: "error"; data?: undefined }>
  | Readonly<{ status: "ready"; data: PermissionsResponse }>;

export type RunTargetPickerProps = Readonly<{
  // null runs on a Skyvern browser; otherwise a desktop machine id.
  value: string | null;
  onChange: (machineId: string | null) => void;
  disabled: boolean;
  workflowPermanentId: string | undefined;
  // The workflow has a computer_use block, so Skyvern cloud can't run it.
  requiresMachine: boolean;
  // true while the workflow's default machine may still be restored, so a run doesn't start on Skyvern cloud by mistake.
  onSettlingChange: (settling: boolean) => void;
}>;
export type DebugBrowserTargetProps = Readonly<{
  // null: a Skyvern cloud browser.
  machineId: string | null;
  onPick: (machineId: string | null) => void;
  disabled: boolean;
}>;
export type MachineBrowserPanelProps = Readonly<{ machineId: string }>;
export type StartRunOnMachine = (
  args: Readonly<{
    machineId: string;
    // A /v1/run/workflows request body.
    body: Record<string, unknown>;
    credentialGetter: CredentialGetter | null;
  }>,
) => Promise<string>;

export type PageSlots = {
  useOrganizationName?: () => string | null;
  credentialConsistentIp?: React.ComponentType<CredentialConsistentIpSlotProps>;
  powerBIDatasetPicker?: React.ComponentType<
    Readonly<{
      credentialSource?: "native" | "nango";
      connectionId: string;
      value: string;
      disabled: boolean;
      onChange: (value: string) => void;
    }>
  >;
  powerBICredentialSelector?: React.ComponentType<PowerBICredentialSelectorProps>;
  powerBIDaxAssist?: React.ComponentType<
    Readonly<{
      credentialSource: "native" | "nango" | undefined;
      connectionId: string;
      datasetId: string;
      currentQuery: string;
      maxRows: number;
      disabled: boolean;
      // False when the editor refused the change, so the assist keeps its suggestion.
      onUse: (query: string) => boolean;
    }>
  >;
  workflowFindingsScope?: React.ComponentType<
    Readonly<{
      workflowPermanentIds: readonly string[];
      children: React.ReactNode;
    }>
  >;
  workflowFindingsTrigger?: React.ComponentType<
    Readonly<{
      workflowPermanentId: string;
      title?: string;
      surface: "list" | "editor";
      placement?: "header";
      reliability?: WorkflowReliability;
      // A header holds the panel's open state, because its "…" menu opens the panel too.
      open?: boolean;
      onOpenChange?: (open: boolean) => void;
      // Takes the focus when the panel closes and the trigger is gone with the last open issue.
      returnFocus?: () => void;
    }>
  > & {
    // A hook: true while the trigger's panel shows the agent's reliability, so the Agent page leaves out its
    // own Reliability block. Without it the block always shows.
    useShowsReliability?: (workflowPermanentId?: string) => boolean;
  };
  // The Issue log's entry in an agent's "…" menu. It shows while the trigger does not: no issue is open.
  workflowFindingsMenuItem?: React.ComponentType<
    Readonly<{
      workflowPermanentId: string;
      onSelect: () => void;
      className?: string;
    }>
  >;
  workflowCuratorSettings?: React.ComponentType<
    Readonly<{ workflowPermanentId: string; readOnly: boolean }>
  >;
  workflowAnalyticsPanel?: React.ComponentType<WorkflowAnalyticsPanelProps>;
  workflowTriggersPanel?: React.ComponentType<WorkflowTriggersPanelProps>;
  workflowStart?: React.ComponentType<
    Readonly<{ workflowPermanentId: string }>
  >;
  // Agent settings' "When it ends" group: the agents that start when this one ends.
  workflowFollowers?: React.ComponentType<
    Readonly<{ workflowPermanentId: string }>
  >;
  // A hook: how many agents start when this one ends, for the group's summary.
  useWorkflowFollowerCount?: (workflowPermanentId: string) => number;
  // The Doc's "Starts when" section: an agent's triggers and schedules.
  workflowDocStartsWhen?: React.ComponentType<WorkflowDocStartsWhenProps>;
  workflowInputFields?: React.ComponentType<
    Readonly<{
      workflowPermanentId: string;
      children: (inputs: ReadonlyArray<WorkflowInputFields>) => React.ReactNode;
    }>
  >;
  // How an agent starts (triggers, schedule, manual), on the Agents list.
  agentStartsBadge?: React.ComponentType<AgentStartsBadgeProps>;
  // A hook (called on every render of an agent row) returning extra items for the agent's ... menu.
  useAgentRowExtraActions?: (
    workflowPermanentId: string,
  ) => ReadonlyArray<RowActionItem>;
  // A hook (called on every render of the block library): the apps whose new emails start the agent, by catalog ID.
  // An app counts also while its trigger is off.
  useWorkflowEmailApps?: (workflowPermanentId: string) => ReadonlySet<string>;
  emberSkillSavedCard?: React.ComponentType<EmberSkillSavedCardProps>;
  // A hook (called on every render of the Ember composer) for the "/" skill picker.
  useEmberSkillPicker?: (args: EmberSkillPickerArgs) => EmberSkillPicker;
  // The Ember trigger card with the trigger's live state and a Turn on switch.
  triggerCreatedCard?: React.ComponentType<TriggerCreatedCardSlotProps>;
  // Ember waits for a fresh trigger count before showing the card for the
  // first time. An open card can use cached data while the list refreshes.
  useNextStepTriggers?: (workflowPermanentId: string) =>
    | Readonly<{
        count: number;
        hasEmailTrigger: boolean;
        canAddEmail: boolean;
        fresh: boolean;
      }>
    | undefined;
  nextStepEmailWay?: React.ComponentType<NextStepWayProps>;
  // Says in the next-step card why a start was refused. Its children are the button that tries it again; at a plan's
  // limit the next plan stands in their place.
  nextStepRefusal?: React.ComponentType<
    Readonly<{ error: unknown; children?: React.ReactNode }>
  >;
  workflowRunsFilterControls?: React.ComponentType;
  workflowRunMilestoneCard?: React.ComponentType<WorkflowRunMilestoneCardProps>;
  firstRunWaitCard?: React.ComponentType<FirstRunWaitCardProps>;
  workflowCreatorDirectory?: React.ComponentType<{
    children: React.ReactNode;
  }>;
  permissions?: PermissionsState;
  // Cards that the Recipes page shows after its own.
  recipeCards?: ReadonlyArray<
    Readonly<{ title: string; description: string; to: string }>
  >;
  // Where a run from the run form executes; both are set together.
  runTargetPicker?: React.ComponentType<RunTargetPickerProps>;
  startRunOnMachine?: StartRunOnMachine;
  // Where the editor's browser runs, as items in the Browser pane's ⋯ menu.
  debugBrowserTarget?: React.ComponentType<DebugBrowserTargetProps>;
  // Shown in the Browser pane in place of a stream when the editor's browser runs on a machine.
  machineBrowserPanel?: React.ComponentType<MachineBrowserPanelProps>;
  // The machine an editor computer_use block run or an Ember test run goes to: This Mac, else the workflow's
  // Run on machine, else null. `wanted` false skips its requests (a hook must still be called).
  useAuthoringMachine?: (
    workflowPermanentId: string | undefined,
    wanted?: boolean,
  ) => AuthoringMachine | null;
};

const PageSlotsContext = createContext<PageSlots>({});

export const PageSlotsProvider = PageSlotsContext.Provider;

// thisMac: the machine is the Mac the desktop app runs on.
export type AuthoringMachine = { id: string; name: string; thisMac?: boolean };

export const noAuthoringMachine = (): AuthoringMachine | null => null;

export function usePageSlots(): PageSlots {
  return useContext(PageSlotsContext);
}

export function isCapabilityAllowed(
  permissions: PermissionsState | undefined,
  capability: string,
): boolean {
  // Missing page slots are the OSS context; Cloud always provides a permission state.
  if (!permissions) return true;
  if (
    permissions.status === "unavailable" &&
    (permissions.personalWorkspaceOwner || permissions.endpointMissing)
  ) {
    return true;
  }
  return (
    permissions.status === "ready" &&
    permissions.data.capabilities.some(
      (item) => item.capability === capability && item.allowed,
    )
  );
}

export function useHasCapability(capability: string): boolean {
  const { permissions } = usePageSlots();
  return isCapabilityAllowed(permissions, capability);
}
