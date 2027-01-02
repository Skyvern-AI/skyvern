import { ChevronLeftIcon, Pencil2Icon, PlayIcon } from "@radix-ui/react-icons";

import {
  Status,
  WorkflowRunApiResponse,
  WorkflowRunStatusApiResponse,
} from "@/api/types";
import { StatusBadge } from "@/components/StatusBadge";
import {
  PhoneCard,
  PhoneCardMeta,
  PhoneList,
  PhoneListMessage,
  PhoneListPanel,
  PhoneListSkeleton,
  PhoneStatusIcon,
} from "@/components/phone/PhoneList";
import {
  PHONE_FILTER_ROW,
  phoneStatusLabel,
} from "@/components/phone/phoneStyles";
import { useIsBelowMd } from "@/hooks/useIsBelowMd";
import { WorkflowRunAttemptChip } from "@/components/WorkflowRunAttemptChip";
import { CredentialFallbackRetryBadge } from "@/components/CredentialFallbackRetryBadge";
import { StatusFilterDropdown } from "@/components/StatusFilterDropdown";
import { Button } from "@/components/ui/button";
import { SimplePagination } from "@/components/ui/pagination";
import { PaginationRange } from "@/components/PaginationRange";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import { Status404 } from "@/components/Status404";
import { isAxiosError } from "axios";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableMessageRow,
  TableRow,
} from "@/components/ui/table";
import {
  basicTimeFormat,
  compactLocalDateTime,
  formatExecutionTime,
} from "@/util/timeFormat";
import CloudContext from "@/store/CloudContext";
import React, { useContext, useEffect, useMemo, useRef, useState } from "react";
import {
  Link,
  useNavigate,
  useParams,
  useSearchParams,
} from "react-router-dom";
import { useWorkflowQuery } from "./hooks/useWorkflowQuery";
import { useWorkflowRunsQuery } from "./hooks/useWorkflowRunsQuery";
import { useWorkflowRunsTotal } from "./hooks/useWorkflowRunsTotal";
import type { WorkflowRunsListFilters } from "./hooks/workflowRunsListParams";
import { useTagKeysQuery } from "./hooks/useTagKeysQuery";
import { useTagValuesQuery } from "./hooks/useTagValuesQuery";
import { useWorkflowTagsBatchQuery } from "./hooks/useWorkflowTagsBatchQuery";
import { TagChip } from "./components/tagging/TagChip";
import { TagChipList } from "./components/tagging/TagChipList";
import { WorkflowActions } from "./WorkflowActions";
import { useDebounce } from "use-debounce";
import { RunParametersDialog } from "./workflowRun/RunParametersDialog";
import { getClient } from "@/api/AxiosClient";
import { useQuery } from "@tanstack/react-query";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { useGlobalWorkflowsQuery } from "./hooks/useGlobalWorkflowsQuery";
import { useWorkflowStudioEnabled } from "@/hooks/useWorkflowStudioEnabled";
import { workflowEditorPath, workflowRunDetailPath } from "./studioNavigation";
import { TableSearchInput } from "@/components/TableSearchInput";
import { WORKFLOW_RUN_SEARCH_FIELDS_HINT } from "@/util/runSearch";
import { useKeywordSearch } from "./hooks/useKeywordSearch";
import { useParameterExpansion } from "./hooks/useParameterExpansion";
import { ParameterDisplayInline } from "./components/ParameterDisplayInline";
import { getOrderedRunParameters } from "./utils";
import { cn, parsePageParam } from "@/util/utils";
import { buildWorkflowAnalyticsPath } from "./workflowAnalyticsPath";
import { usePostHogFeatureFlagVariantKey as useFeatureFlagVariantKey } from "@/hooks/usePostHogFeatureFlag";
import { EXPERIMENT, isABVariant } from "@/util/onboarding/experimentConfig";
import { useWorkflowTaggingEnabled } from "@/hooks/useWorkflowTaggingEnabled";
import { useOnboardingStateOptional } from "@/store/onboarding/useOnboardingState";
import { OnboardingEmptyState } from "@/components/onboarding/OnboardingEmptyState";
import { usePageSlots } from "@/store/PageSlots";
import { resolveRunWindow } from "./resolveRunWindow";
import { useRunTagsBatchQuery } from "@/routes/tasks/hooks/useRunTagsBatchQuery";
import { useRunTagSuggestionsQuery } from "@/routes/tasks/hooks/useRunTagSuggestionsQuery";
import {
  SELECTION_GUTTER_TABLE_CONTAINER,
  SelectionCheckboxCell,
  SelectionHeaderCheckboxCell,
} from "@/components/SelectionCheckbox";
import { useRowSelection } from "@/hooks/useRowSelection";
import { RunBulkActionBar } from "@/routes/runs/RunBulkActionBar";
import { RunRowActions } from "@/routes/runs/RunRowActions";
import { parseStatusParam } from "@/routes/runs/statusFilterParam";
import { WorkflowReliabilityPanel } from "./workflowRun/WorkflowReliabilityPanel";
import { RunOutcomeRiskMarker } from "./workflowRun/RunOutcomeRiskMarker";
import { neverStartedReason } from "./workflowRun/failureReasonFormat";
import { useRunsHealSummaryBatchQuery } from "./hooks/useRunsHealSummaryBatchQuery";
import {
  getFailureCategoryDisplay,
  getPrimaryFailureCategory,
} from "@/util/failureCategoryDisplay";

function WorkflowPage() {
  const { workflowPermanentId } = useParams();
  const isCloud = useContext(CloudContext);
  const onboarding = useOnboardingStateOptional();
  const isNewUser = onboarding?.isNewUser ?? false;
  const onboardingState = onboarding?.state ?? null;
  const onboardingFlag = useFeatureFlagVariantKey(EXPERIMENT.flagKey);
  const [searchParams, setSearchParams] = useSearchParams();
  // Snapped once on mount so the window stays stable across unrelated
  // searchParams changes (page flips, search) instead of re-sampling `now`.
  const runWindowNow = useRef(new Date());
  const runIdsParam = searchParams.get("run_ids");
  const affectedRunIds = useMemo(
    () => runIdsParam?.split(",").filter(Boolean) ?? [],
    [runIdsParam],
  );
  const filteringByRunIds = affectedRunIds.length > 0;
  // A run-ID filter lists exactly those runs, so no period window may hide any of them.
  const runWindow = useMemo(
    () =>
      filteringByRunIds
        ? {}
        : resolveRunWindow(searchParams, runWindowNow.current),
    [searchParams, filteringByRunIds],
  );
  const page = parsePageParam(searchParams.get("page"));
  const statusFilters = useMemo(
    () => parseStatusParam(searchParams.get("status")),
    [searchParams],
  );
  const navigate = useNavigate();
  const studioEnabled = useWorkflowStudioEnabled();

  const PAGE_SIZE_OPTIONS = ["10", "25", "50"];
  const pageSize = Number(searchParams.get("page_size") || "10");
  // The URL owns the query so a navigate-in-then-back round trip restores it;
  // the mirrored state keeps typing instant instead of awaiting the navigation.
  const searchParam = searchParams.get("search") ?? "";
  const [search, setSearch] = useState(searchParam);
  useEffect(() => {
    setSearch(searchParam);
  }, [searchParam]);
  const [debouncedSearch] = useDebounce(search, 500);
  const [openRunParams, setOpenRunParams] = useState<string | null>(null);
  const { matchesParameter } = useKeywordSearch(debouncedSearch);
  const { expandedRows, toggleExpanded: toggleParametersExpanded } =
    useParameterExpansion();

  const taggingEnabled = useWorkflowTaggingEnabled();

  const {
    data: workflow,
    isLoading: workflowIsLoading,
    isError: workflowIsError,
    error: workflowError,
  } = useWorkflowQuery({
    workflowPermanentId,
  });
  // A soft-deleted agent also 404s, but its run history is still listed, so
  // only an agent without any runs (ignoring filters) gets the 404 page.
  const workflowNotFound =
    isAxiosError(workflowError) && workflowError.response?.status === 404;
  // Without the list of ready-made agents, one of them also 404s, and the list may come later than that answer.
  const { data: readyMadeAgents, isUnavailable: isListUnavailable } =
    useGlobalWorkflowsQuery();
  const mayBeReadyMade =
    isListUnavailable ||
    readyMadeAgents?.some(
      (agent) => agent.workflow_permanent_id === workflowPermanentId,
    );
  const { data: latestRuns, isLoading: latestRunsIsLoading } =
    useWorkflowRunsQuery({
      workflowPermanentId,
      page: 1,
      pageSize: 1,
      includeEmberRuns: true,
      enabled: workflowNotFound,
    });

  const runsListFilters: WorkflowRunsListFilters = {
    statusFilters,
    search: debouncedSearch,
    createdAtStart: runWindow.createdAtStart,
    createdAtEnd: runWindow.createdAtEnd,
    includeEmberRuns: true,
    runIds: filteringByRunIds ? affectedRunIds : undefined,
  };
  const { data: workflowRuns, isLoading } = useWorkflowRunsQuery({
    workflowPermanentId,
    ...runsListFilters,
    page,
    pageSize,
    refetchOnMount: "always",
  });
  const runsTotal = useWorkflowRunsTotal({
    workflowPermanentId,
    ...runsListFilters,
    refetchOnMount: "always",
  });

  // A full last page keeps Next enabled, so an empty page right after a page
  // with rows steps back one; any other empty page (a deep link) goes to page 1.
  const lastPageWithRows = useRef<number | null>(null);
  useEffect(() => {
    if (isLoading || !workflowRuns) return;
    if (workflowRuns.length > 0) {
      lastPageWithRows.current = page;
    } else if (page > 1) {
      const params = new URLSearchParams(searchParams);
      params.set(
        "page",
        lastPageWithRows.current === page - 1 ? String(page - 1) : "1",
      );
      setSearchParams(params, { replace: true });
    }
  }, [workflowRuns, isLoading, page, searchParams, setSearchParams]);

  const { data: workflowTagsMap = {} } = useWorkflowTagsBatchQuery(
    workflowPermanentId ? [workflowPermanentId] : [],
    { enabled: taggingEnabled },
  );
  const workflowTags = workflowPermanentId
    ? workflowTagsMap[workflowPermanentId]
    : undefined;
  const { data: tagKeys = [] } = useTagKeysQuery({ enabled: taggingEnabled });
  const tagDescriptions = useMemo(
    () =>
      new Map(
        tagKeys.map((tagKey): [string, string | null] => [
          tagKey.key,
          tagKey.description,
        ]),
      ),
    [tagKeys],
  );
  const { data: tagColors } = useTagValuesQuery({ enabled: taggingEnabled });
  const runIds = useMemo(
    () => (workflowRuns ?? []).map((r) => r.workflow_run_id),
    [workflowRuns],
  );
  const { data: runTagsMap = {} } = useRunTagsBatchQuery(runIds, {
    enabled: taggingEnabled,
  });
  const { data: runHealMap = {} } = useRunsHealSummaryBatchQuery(runIds);
  const { data: runTagSuggestions } = useRunTagSuggestionsQuery({
    enabled: taggingEnabled,
  });
  const tagFilterKeys = useMemo(
    () =>
      (runTagSuggestions?.keys ?? []).map((key) => ({
        key,
        description: null,
        workflow_count: 0,
      })),
    [runTagSuggestions?.keys],
  );
  const selectableRuns = taggingEnabled ? (workflowRuns ?? []) : [];
  const showCheckbox = selectableRuns.length > 0;
  const columnCount = showCheckbox ? 7 : 6;
  const isPhone = useIsBelowMd();
  const {
    selectedItems: selectedRuns,
    isSelected,
    allSelected,
    someSelected,
    indexById: selectableIndexById,
    handleSelect,
    toggleSelectAll,
    clearSelection,
  } = useRowSelection({
    items: selectableRuns,
    getId: (run) => run.workflow_run_id,
    resetKey: JSON.stringify([
      page,
      statusFilters,
      debouncedSearch,
      runWindow.createdAtStart,
      runWindow.createdAtEnd,
      runIdsParam,
      workflowPermanentId,
      taggingEnabled,
    ]),
    anchorResetKey: pageSize,
  });

  const {
    workflowAnalyticsPanel: WorkflowAnalyticsPanel,
    workflowRunsFilterControls: WorkflowRunsFilterControls,
  } = usePageSlots();

  if (!workflowPermanentId) {
    return null; // this should never happen
  }

  // Only a lookup that succeeded with zero runs proves the agent is gone.
  if (workflowNotFound && latestRuns?.length === 0) {
    return <Status404 />;
  }
  if (workflowNotFound && latestRunsIsLoading) {
    return null;
  }
  const titleInRuns = (latestRuns ?? workflowRuns)?.[0]?.workflow_title;
  const deletedTitle = titleInRuns && `${titleInRuns} (deleted)`;
  const titleWithoutAgent = mayBeReadyMade ? titleInRuns : deletedTitle;
  const agentTitle = workflowNotFound ? titleWithoutAgent : workflow?.title;
  const analyticsPath = isCloud
    ? buildWorkflowAnalyticsPath(workflowPermanentId)
    : undefined;

  const analyticsWorkflow =
    workflow?.workflow_permanent_id === workflowPermanentId
      ? workflow
      : undefined;
  // A disabled or placeholder workflow query is not loading, but its data is not this agent's yet.
  const analyticsWorkflowIsLoading = !analyticsWorkflow && !workflowIsError;

  const runRows = workflowRuns?.map((workflowRun) => {
    const workflowRunId = workflowRun.workflow_run_id ?? "";

    const isExpanded = expandedRows.has(workflowRun.workflow_run_id);

    const runTags = runTagsMap[workflowRun.workflow_run_id];
    const selectableIndex =
      selectableIndexById.get(workflowRun.workflow_run_id) ?? -1;
    const isRowSelected = isSelected(workflowRun.workflow_run_id);
    const runPath = workflowRunDetailPath(workflowRun.workflow_run_id);

    const reason = runReasonLabel(workflowRun);
    const phoneCard = (kebab: React.ReactNode) => (
      <PhoneCard
        to={runPath}
        leading={<PhoneStatusIcon status={workflowRun.status} />}
        title={compactLocalDateTime(workflowRun.created_at)}
        selection={
          selectableIndex < 0
            ? undefined
            : {
                active: selectedRuns.length > 0,
                selected: isRowSelected,
                onToggle: () => handleSelect(selectableIndex, false),
                label: `Select ${workflowRunId}`,
              }
        }
        trailing={kebab}
      >
        <PhoneCardMeta>
          <span className="font-medium text-foreground/80">
            {phoneStatusLabel(workflowRun.status)}
          </span>
          {workflowRun.finished_at ? (
            <span>
              {formatExecutionTime(
                workflowRun.started_at ?? workflowRun.created_at,
                workflowRun.finished_at,
              )}
            </span>
          ) : null}
          {workflowRun.ember_session_id && <span>via Ember</span>}
        </PhoneCardMeta>
        {reason ? (
          <div className="line-clamp-2 [overflow-wrap:anywhere]">{reason}</div>
        ) : null}
        <div className="flex flex-wrap items-center gap-1.5 empty:hidden">
          <WorkflowRunAttemptChip
            attempt={workflowRun.attempt}
            retryPending={workflowRun.retry_pending}
            nextAttemptAt={workflowRun.next_attempt_at}
          />
          <CredentialFallbackRetryBadge
            retriedFromWorkflowRunId={workflowRun.retried_from_workflow_run_id}
          />
          <RunOutcomeRiskMarker
            outcomeRisk={
              (runHealMap[workflowRun.workflow_run_id]?.blocks_outcome_risk
                ?.length ?? 0) > 0
            }
          />
        </div>
        {taggingEnabled && runTags?.length ? (
          <TagChipList
            tags={runTags}
            descriptions={tagDescriptions}
            colors={tagColors}
            maxVisible={2}
            hideSystemTags
            compact
          />
        ) : null}
      </PhoneCard>
    );

    const mainRow = (kebab: React.ReactNode) => (
      <TableRow
        onClick={(event) => {
          if (event.ctrlKey || event.metaKey) {
            window.open(
              window.location.origin + runPath,
              "_blank",
              "noopener,noreferrer",
            );
            return;
          }
          navigate(runPath);
        }}
        className="group/row cursor-pointer select-none"
        data-state={isRowSelected ? "selected" : undefined}
      >
        {showCheckbox && (
          <SelectionCheckboxCell
            index={selectableIndex}
            checked={isRowSelected}
            hasSelection={selectedRuns.length > 0}
            onSelect={handleSelect}
            ariaLabel={`Select ${workflowRun.workflow_run_id}`}
            gutter
          />
        )}
        <TableCell className="pl-0">
          <div className="flex items-center gap-2">
            <StatusBadge status={workflowRun.status} />
            <WorkflowRunAttemptChip
              attempt={workflowRun.attempt}
              retryPending={workflowRun.retry_pending}
              nextAttemptAt={workflowRun.next_attempt_at}
            />
            <CredentialFallbackRetryBadge
              retriedFromWorkflowRunId={
                workflowRun.retried_from_workflow_run_id
              }
            />
            <RunOutcomeRiskMarker
              outcomeRisk={
                (runHealMap[workflowRun.workflow_run_id]?.blocks_outcome_risk
                  ?.length ?? 0) > 0
              }
            />
            <span className="text-xs text-muted-foreground md:hidden">
              {compactLocalDateTime(workflowRun.created_at)}
              {" · "}
              {formatExecutionTime(
                workflowRun.started_at ?? workflowRun.created_at,
                workflowRun.finished_at,
              )}
            </span>
          </div>
        </TableCell>
        <RunReasonCell run={workflowRun} />
        <TableCell className={cn(WIDE_ONLY, "text-sm text-muted-foreground")}>
          <div className="flex min-w-0 items-center gap-2">
            <span className="min-w-0 truncate">{workflowRunId}</span>
            {workflowRun.ember_session_id ? (
              <span className="shrink-0">via Ember</span>
            ) : null}
            {taggingEnabled && runTags?.length ? (
              <TagChipList
                tags={runTags}
                descriptions={tagDescriptions}
                colors={tagColors}
                maxVisible={2}
                hideSystemTags
                compact
                className="shrink-0"
              />
            ) : null}
          </div>
        </TableCell>
        <TableCell
          className={cn(WIDE_ONLY, "text-muted-foreground")}
          title={basicTimeFormat(workflowRun.created_at)}
        >
          {compactLocalDateTime(workflowRun.created_at)}
        </TableCell>
        <TableCell
          className={cn(WIDE_ONLY, "tabular-nums text-muted-foreground")}
        >
          {formatExecutionTime(
            workflowRun.started_at ?? workflowRun.created_at,
            workflowRun.finished_at,
          )}
        </TableCell>
        <TableCell>
          {/* Holds the kebab's size while a selection hides it, so rows and columns don't shift. */}
          <div className="flex min-h-9 min-w-9 justify-end gap-2">{kebab}</div>
        </TableCell>
      </TableRow>
    );

    const expandedParameters = isExpanded ? (
      <WorkflowRunParameters
        workflowPermanentId={workflowPermanentId}
        workflowRunId={workflowRun.workflow_run_id}
        workflow={workflow}
        searchQuery={debouncedSearch}
        keywordMatchesParameter={matchesParameter}
      />
    ) : null;

    return (
      <React.Fragment key={workflowRun.workflow_run_id}>
        <RunRowActions
          runId={workflowRun.workflow_run_id}
          runPath={runPath}
          taggable={taggingEnabled}
          currentTags={runTags ?? []}
          tagKeys={tagFilterKeys}
          labelSuggestions={runTagSuggestions?.labels ?? []}
          valueSuggestionsByKey={runTagSuggestions?.valuesByKey}
          selectedCount={selectedRuns.length}
          onNavigate={navigate}
          inputsToggle={{
            expanded: isExpanded,
            onToggle: () =>
              toggleParametersExpanded(workflowRun.workflow_run_id),
          }}
        >
          {isPhone ? phoneCard : mainRow}
        </RunRowActions>
        {expandedParameters &&
          (isPhone ? (
            <PhoneListPanel>{expandedParameters}</PhoneListPanel>
          ) : (
            <TableRow key={`${workflowRun.workflow_run_id}-params`}>
              <TableCell
                colSpan={columnCount}
                className="bg-slate-50 dark:bg-slate-900/50"
              >
                {expandedParameters}
              </TableCell>
            </TableRow>
          ))}
      </React.Fragment>
    );
  });

  return (
    <div className="space-y-8">
      <header className="flex flex-col gap-4">
        <div className="flex flex-col gap-3 md:flex-row md:justify-between md:gap-4">
          <div className="flex min-w-0 flex-col gap-1">
            {workflowIsLoading ? (
              <>
                <Skeleton className="h-7 w-72" />
                <Skeleton className="h-4 w-56" />
              </>
            ) : (
              <>
                <div className="flex min-w-0 items-baseline gap-2 text-xl font-semibold max-md:flex-col max-md:items-start max-md:gap-0.5">
                  <Link
                    to="/agents"
                    className="shrink-0 text-muted-foreground hover:text-foreground max-md:-ml-1 max-md:inline-flex max-md:h-9 max-md:items-center max-md:gap-0.5 max-md:text-sm max-md:font-medium"
                  >
                    <ChevronLeftIcon className="size-4 md:hidden" />
                    Agents
                  </Link>
                  <span
                    aria-hidden="true"
                    className="text-muted-foreground max-md:hidden"
                  >
                    /
                  </span>
                  <h1 className="min-w-0 max-md:line-clamp-2 max-md:text-[22px] max-md:leading-7 md:truncate">
                    {agentTitle}
                  </h1>
                </div>
                <div className="flex min-w-0 flex-wrap items-center gap-2 text-sm text-muted-foreground">
                  <span className="min-w-0 truncate max-md:hidden">
                    {workflowPermanentId}
                  </span>
                  {taggingEnabled && workflowTags && workflowTags.length > 0 ? (
                    <TagChipList
                      tags={workflowTags}
                      descriptions={tagDescriptions}
                      colors={tagColors}
                      maxVisible={6}
                      compact
                      className="min-w-0 flex-wrap"
                    />
                  ) : null}
                </div>
              </>
            )}
          </div>
          <div className="flex gap-2 max-md:[&>a]:h-11 max-md:[&>a]:flex-1 max-md:[&>button]:order-last max-md:[&>button]:size-11 max-md:[&>button]:shrink-0">
            {workflow && (
              <WorkflowActions
                key={workflow.workflow_permanent_id}
                workflow={workflow}
                onSuccessfullyDeleted={() => navigate("/agents")}
                analyticsPath={analyticsPath}
              />
            )}
            {workflowNotFound ? null : (
              <>
                <Button asChild variant="secondary">
                  <Link
                    to={workflowEditorPath(workflowPermanentId, studioEnabled)}
                    data-testid="workflow-open-editor-link"
                  >
                    <Pencil2Icon className="mr-2 size-4" />
                    Edit
                  </Link>
                </Button>
                <Button asChild>
                  <Link to={`/agents/${workflowPermanentId}/run`}>
                    <PlayIcon className="mr-2 size-4" />
                    Run
                  </Link>
                </Button>
              </>
            )}
          </div>
        </div>
        {WorkflowAnalyticsPanel && !filteringByRunIds ? (
          <WorkflowAnalyticsPanel
            workflowPermanentId={workflowPermanentId}
            workflow={analyticsWorkflow}
            workflowIsLoading={analyticsWorkflowIsLoading}
          />
        ) : null}
        <WorkflowReliabilityPanel
          workflowPermanentId={workflowPermanentId}
          triggerMounted={!!analyticsWorkflow}
        />
      </header>
      <div className="space-y-4">
        {!isLoading &&
        workflowRuns?.length === 0 &&
        statusFilters.length === 0 &&
        !filteringByRunIds &&
        !debouncedSearch &&
        isNewUser &&
        onboardingState?.first_run_at === null &&
        isABVariant(onboardingFlag) ? (
          <div className="rounded-md border">
            <OnboardingEmptyState
              surface="runs"
              icon={<PlayIcon className="h-6 w-6" />}
              title="No runs yet for this workflow"
              description="Run this workflow to see results here. Each run tracks status, parameters, and duration."
              primaryAction={{
                label: "Run this workflow",
                onClick: () => navigate(`/agents/${workflowPermanentId}/run`),
              }}
              secondaryAction={{
                label: "View documentation",
                onClick: () =>
                  window.open(
                    "https://docs.skyvern.com",
                    "_blank",
                    "noopener,noreferrer",
                  ),
              }}
            />
          </div>
        ) : (
          <>
            <div className="flex flex-wrap items-center justify-between gap-4 gap-y-2">
              <div className="flex w-full flex-wrap items-center gap-2 sm:w-auto">
                <TableSearchInput
                  value={search}
                  onChange={(value) => {
                    setSearch(value);
                    const params = new URLSearchParams(searchParams);
                    if (value === "") {
                      params.delete("search");
                    } else {
                      params.set("search", value);
                    }
                    params.set("page", "1");
                    setSearchParams(params, { replace: true });
                  }}
                  placeholder="Search by run ID, input, credential..."
                  title={WORKFLOW_RUN_SEARCH_FIELDS_HINT}
                  className="w-full sm:w-48 lg:w-72"
                />
                {/* The table header holds these two filters, and phones have no table. */}
                {isPhone ? (
                  <div
                    className={cn("flex items-center gap-2", PHONE_FILTER_ROW)}
                  >
                    <StatusFilterDropdown
                      values={statusFilters}
                      onChange={(filters) => {
                        const params = new URLSearchParams(searchParams);
                        if (filters.length === 0) {
                          params.delete("status");
                        } else {
                          params.set("status", filters.join(","));
                        }
                        params.set("page", "1");
                        setSearchParams(params, { replace: true });
                      }}
                    />
                    {WorkflowRunsFilterControls && !filteringByRunIds ? (
                      <div className="flex h-10 items-center gap-1 rounded-full border border-input pl-4 pr-2 text-sm font-medium">
                        Created at
                        <WorkflowRunsFilterControls />
                      </div>
                    ) : null}
                  </div>
                ) : null}
                {filteringByRunIds ? (
                  <TagChip
                    tagKey={null}
                    value={`Affected runs (${affectedRunIds.length})`}
                    onRemove={() => {
                      const params = new URLSearchParams(searchParams);
                      params.delete("run_ids");
                      params.set("page", "1");
                      setSearchParams(params, { replace: true });
                    }}
                  />
                ) : null}
              </div>
            </div>
            <div>
              {isPhone ? (
                isLoading ? (
                  <PhoneListSkeleton />
                ) : workflowRuns?.length === 0 ? (
                  <PhoneListMessage>No agent runs found</PhoneListMessage>
                ) : (
                  <PhoneList>{runRows}</PhoneList>
                )
              ) : (
                <Table
                  className="md:min-w-[960px]"
                  containerClassName={SELECTION_GUTTER_TABLE_CONTAINER}
                >
                  <TableHeader>
                    <TableRow className="group/header">
                      {showCheckbox && (
                        <SelectionHeaderCheckboxCell
                          allSelected={allSelected}
                          someSelected={someSelected}
                          hasSelection={selectedRuns.length > 0}
                          onToggleAll={toggleSelectAll}
                          ariaLabel="Select all runs"
                          gutter
                        />
                      )}
                      <TableHead className="pl-0 md:w-[18%]">
                        <div className="flex items-center gap-1">
                          Status
                          <StatusFilterDropdown
                            trigger="column"
                            values={statusFilters}
                            onChange={(filters) => {
                              const params = new URLSearchParams(searchParams);
                              if (filters.length === 0) {
                                params.delete("status");
                              } else {
                                params.set("status", filters.join(","));
                              }
                              params.set("page", "1");
                              setSearchParams(params, { replace: true });
                            }}
                          />
                        </div>
                      </TableHead>
                      <TableHead className={cn(WIDE_ONLY, "w-[20%]")}>
                        Failure reason
                      </TableHead>
                      <TableHead className={cn(WIDE_ONLY, "w-[22%]")}>
                        Run ID
                      </TableHead>
                      <TableHead className={cn(WIDE_ONLY, "w-[16%]")}>
                        <div className="flex items-center gap-1">
                          Created at
                          {WorkflowRunsFilterControls && !filteringByRunIds ? (
                            <WorkflowRunsFilterControls />
                          ) : null}
                        </div>
                      </TableHead>
                      <TableHead className={cn(WIDE_ONLY, "w-[12%]")}>
                        Duration
                      </TableHead>
                      <TableHead className="w-12 md:w-[12%]">
                        <span className="sr-only">Actions</span>
                      </TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {isLoading ? (
                      <TableMessageRow colSpan={columnCount}>
                        Loading runs…
                      </TableMessageRow>
                    ) : workflowRuns?.length === 0 ? (
                      <TableMessageRow colSpan={columnCount}>
                        No agent runs found
                      </TableMessageRow>
                    ) : (
                      runRows
                    )}
                  </TableBody>
                </Table>
              )}
              {taggingEnabled && selectedRuns.length > 0 ? (
                <RunBulkActionBar
                  selectedRunIds={selectedRuns.map(
                    (run) => run.workflow_run_id,
                  )}
                  runTagsMap={runTagsMap}
                  tagKeys={tagFilterKeys}
                  labelSuggestions={runTagSuggestions?.labels ?? []}
                  valueSuggestionsByKey={runTagSuggestions?.valuesByKey}
                  onSelectAll={allSelected ? undefined : toggleSelectAll}
                  onClearSelection={clearSelection}
                />
              ) : null}
              <RunParametersDialog
                open={openRunParams !== null}
                onOpenChange={(open) => {
                  if (!open) setOpenRunParams(null);
                }}
                workflowPermanentId={workflowPermanentId}
                workflowRunId={openRunParams}
              />
              <div
                className={cn(
                  "relative flex flex-col items-center gap-2 px-3 py-3 sm:block",
                  page === 1 &&
                    !!workflowRuns &&
                    workflowRuns.length < pageSize &&
                    "max-md:hidden",
                )}
              >
                <div className="flex items-center gap-2 text-sm max-md:hidden sm:absolute sm:left-3 sm:top-3 md:top-1/2 md:-translate-y-1/2">
                  <span className="text-muted-foreground">Items per page</span>
                  <Select
                    value={String(pageSize)}
                    onValueChange={(size) => {
                      const params = new URLSearchParams(searchParams);
                      params.set("page_size", size);
                      params.set("page", "1");
                      setSearchParams(params, { replace: true });
                    }}
                  >
                    <SelectTrigger className="w-[65px]">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      {PAGE_SIZE_OPTIONS.map((size) => (
                        <SelectItem key={size} value={size}>
                          {size}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </div>
                <SimplePagination
                  className="pt-0"
                  page={page}
                  hasNext={!workflowRuns || workflowRuns.length >= pageSize}
                  onPageChange={(nextPage) => {
                    const params = new URLSearchParams(searchParams);
                    params.set("page", String(nextPage));
                    setSearchParams(params, { replace: true });
                  }}
                />
                <PaginationRange
                  page={page}
                  pageSize={pageSize}
                  rowCount={isLoading ? undefined : workflowRuns?.length}
                  total={runsTotal.total}
                  onMismatch={runsTotal.refetch}
                />
              </div>
            </div>
          </>
        )}
      </div>
    </div>
  );
}

const REASON_STATUSES: ReadonlySet<Status> = new Set([
  Status.Failed,
  Status.Terminated,
  Status.TimedOut,
]);

// Phones keep Status (with the date under it) and the row actions; the other columns return at md.
const WIDE_ONLY = "hidden md:table-cell";

function runReasonLabel(run: WorkflowRunApiResponse): string | null {
  const reason = neverStartedReason(run);
  if (reason) {
    return reason;
  }
  const primary = REASON_STATUSES.has(run.status)
    ? getPrimaryFailureCategory(run.failure_category)
    : null;
  return primary ? getFailureCategoryDisplay(primary).label : null;
}

function RunReasonCell({ run }: { run: WorkflowRunApiResponse }) {
  const label = runReasonLabel(run);
  if (!label) {
    return <TableCell className={WIDE_ONLY} />;
  }
  return (
    <TableCell className={cn(WIDE_ONLY, "max-w-0")}>
      <span className="block truncate" title={label}>
        {label}
      </span>
    </TableCell>
  );
}

type WorkflowRunParametersProps = {
  workflowPermanentId: string;
  workflowRunId: string;
  workflow: Awaited<ReturnType<typeof useWorkflowQuery>>["data"];
  searchQuery: string;
  keywordMatchesParameter: (parameter: {
    key: string;
    value: unknown;
    description?: string | null;
  }) => boolean;
};

function WorkflowRunParameters({
  workflowPermanentId,
  workflowRunId,
  workflow,
  searchQuery,
  keywordMatchesParameter,
}: WorkflowRunParametersProps) {
  const { data: globalWorkflows } = useGlobalWorkflowsQuery();
  const credentialGetter = useCredentialGetter();

  const isGlobalWorkflow =
    globalWorkflows?.some(
      (wf) => wf.workflow_permanent_id === workflowPermanentId,
    ) ?? false;

  const { data: run, isLoading } = useQuery<WorkflowRunStatusApiResponse>({
    queryKey: [
      "workflowRun",
      workflowPermanentId,
      workflowRunId,
      "params",
      isGlobalWorkflow,
    ],
    queryFn: async () => {
      const client = await getClient(credentialGetter);
      const params = new URLSearchParams();
      if (isGlobalWorkflow) {
        params.set("template", "true");
      }
      return client
        .get(`/workflows/${workflowPermanentId}/runs/${workflowRunId}`, {
          params,
        })
        .then((r) => r.data);
    },
    enabled: Boolean(workflowPermanentId && workflowRunId),
  });

  if (isLoading) {
    return (
      <div className="ml-8 py-4">
        <Skeleton className="h-20 w-full" />
      </div>
    );
  }

  if (!run || !run.parameters || Object.keys(run.parameters).length === 0) {
    return (
      <div className="ml-8 py-4 text-sm text-muted-foreground">
        No inputs for this run
      </div>
    );
  }

  // Create a map of parameter definitions by key
  const defByKey = new Map(
    (workflow?.workflow_definition.parameters ?? []).map((p) => [p.key, p]),
  );

  const parameterItems = getOrderedRunParameters(
    workflow?.workflow_definition.parameters,
    run.parameters,
  ).map(([key, value]) => {
    const def = defByKey.get(key);
    const description = def && "description" in def ? def.description : null;
    return {
      key,
      value,
      description,
    };
  });

  return (
    <ParameterDisplayInline
      parameters={parameterItems}
      searchQuery={searchQuery}
      keywordMatchesParameter={keywordMatchesParameter}
    />
  );
}

export { WorkflowPage };
