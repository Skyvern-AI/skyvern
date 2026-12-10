import {
  BarChartIcon,
  MixerHorizontalIcon,
  Pencil2Icon,
  PlayIcon,
} from "@radix-ui/react-icons";

import { WorkflowRunStatusApiResponse } from "@/api/types";
import { StatusBadge } from "@/components/StatusBadge";
import { WorkflowRunAttemptChip } from "@/components/WorkflowRunAttemptChip";
import { CredentialFallbackRetryBadge } from "@/components/CredentialFallbackRetryBadge";
import { StatusFilterDropdown } from "@/components/StatusFilterDropdown";
import { Button } from "@/components/ui/button";
import { SimplePagination } from "@/components/ui/pagination";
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
import { cn } from "@/util/utils";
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
import { useTagKeysQuery } from "./hooks/useTagKeysQuery";
import { useTagValuesQuery } from "./hooks/useTagValuesQuery";
import { useWorkflowTagsBatchQuery } from "./hooks/useWorkflowTagsBatchQuery";
import { TagChip } from "./components/tagging/TagChip";
import { TagChipList } from "./components/tagging/TagChipList";
import { TagFilterControl } from "./components/tagging/TagFilterControl";
import { useRunTagFilterParam } from "./hooks/useRunTagFilterParam";
import { WorkflowActions } from "./WorkflowActions";
import { useDebounce } from "use-debounce";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";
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
import { buildWorkflowAnalyticsPath } from "./workflowAnalyticsPath";
import { usePostHogFeatureFlagVariantKey as useFeatureFlagVariantKey } from "@/hooks/usePostHogFeatureFlag";
import { EXPERIMENT, isABVariant } from "@/util/onboarding/experimentConfig";
import {
  useUrlTagFilter,
  useWorkflowTaggingEnabled,
} from "@/hooks/useWorkflowTaggingEnabled";
import { useOnboardingStateOptional } from "@/store/onboarding/useOnboardingState";
import { OnboardingEmptyState } from "@/components/onboarding/OnboardingEmptyState";
import { usePageSlots } from "@/store/PageSlots";
import { resolveRunWindow } from "./resolveRunWindow";
import { useRunTagsBatchQuery } from "@/routes/tasks/hooks/useRunTagsBatchQuery";
import { useRunTagSuggestionsQuery } from "@/routes/tasks/hooks/useRunTagSuggestionsQuery";
import {
  SelectionCheckboxCell,
  SelectionHeaderCheckboxCell,
} from "@/components/SelectionCheckbox";
import { useRowSelection } from "@/hooks/useRowSelection";
import { RunBulkActionBar } from "@/routes/runs/RunBulkActionBar";
import { RunRowActions } from "@/routes/runs/RunRowActions";
import { parseStatusParam } from "@/routes/runs/statusFilterParam";
import { WorkflowReliabilityPanel } from "./workflowRun/WorkflowReliabilityPanel";
import { RunOutcomeRiskMarker } from "./workflowRun/RunOutcomeRiskMarker";
import { useRunsHealSummaryBatchQuery } from "./hooks/useRunsHealSummaryBatchQuery";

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
  const page = searchParams.get("page") ? Number(searchParams.get("page")) : 1;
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

  const { tagTerms, tagsParam, writeTagsParam } = useRunTagFilterParam(
    searchParams,
    setSearchParams,
  );

  const taggingEnabled = useWorkflowTaggingEnabled();
  // A stale ?tags= URL param would 403 the request when tagging is off.
  const { tags: urlTags, hold: holdForTaggingFlag } =
    useUrlTagFilter(tagsParam);

  const {
    data: workflow,
    isLoading: workflowIsLoading,
    isError: workflowIsError,
    error: workflowError,
  } = useWorkflowQuery({
    workflowPermanentId,
  });
  // useWorkflowQuery stays disabled (never loading, never errored) when this one fails.
  const { isError: globalWorkflowsIsError } = useGlobalWorkflowsQuery();
  // A soft-deleted agent also 404s, but its run history is still listed, so
  // only an agent without any runs (ignoring filters) gets the 404 page.
  const workflowNotFound =
    isAxiosError(workflowError) && workflowError.response?.status === 404;
  const { data: latestRuns, isLoading: latestRunsIsLoading } =
    useWorkflowRunsQuery({
      workflowPermanentId,
      page: 1,
      pageSize: 1,
      includeEmberRuns: true,
      enabled: workflowNotFound,
    });

  const { data: workflowRuns, isLoading: isRunsQueryLoading } =
    useWorkflowRunsQuery({
      workflowPermanentId,
      statusFilters,
      page,
      pageSize,
      search: debouncedSearch,
      createdAtStart: runWindow.createdAtStart,
      createdAtEnd: runWindow.createdAtEnd,
      tags: urlTags || undefined,
      includeEmberRuns: true,
      runIds: filteringByRunIds ? affectedRunIds : undefined,
      enabled: !holdForTaggingFlag,
      refetchOnMount: "always",
    });
  const isLoading = isRunsQueryLoading || holdForTaggingFlag;

  useEffect(() => {
    if (!isLoading && workflowRuns && workflowRuns.length === 0 && page > 1) {
      const params = new URLSearchParams(searchParams);
      params.set("page", String(page - 1));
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
  const columnCount = showCheckbox ? 6 : 5;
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
      tagsParam,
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
  const deletedWorkflowTitle = (latestRuns ?? workflowRuns)?.[0]
    ?.workflow_title;

  const analyticsWorkflow =
    workflow?.workflow_permanent_id === workflowPermanentId
      ? workflow
      : undefined;
  // A disabled or placeholder workflow query is not loading, but its data is not this agent's yet.
  const analyticsWorkflowIsLoading =
    !analyticsWorkflow && !workflowIsError && !globalWorkflowsIsError;

  return (
    <div className="space-y-8">
      <header className="flex flex-col gap-4">
        <div className="flex justify-between">
          <div className="flex flex-wrap items-center gap-x-4 gap-y-1.5">
            <div className="flex flex-col gap-0.5">
              {workflowIsLoading ? (
                <>
                  <Skeleton className="h-7 w-56" />
                  <Skeleton className="h-7 w-56" />
                </>
              ) : (
                <>
                  <h1 className="text-lg font-semibold">
                    {workflowNotFound
                      ? deletedWorkflowTitle &&
                        `${deletedWorkflowTitle} (deleted)`
                      : workflow?.title}
                  </h1>
                  <h2 className="text-sm text-muted-foreground">
                    {workflowPermanentId}
                  </h2>
                </>
              )}
            </div>
            {taggingEnabled &&
            !workflowIsLoading &&
            workflowTags &&
            workflowTags.length > 0 ? (
              <TagChipList
                tags={workflowTags}
                descriptions={tagDescriptions}
                colors={tagColors}
                maxVisible={6}
              />
            ) : null}
          </div>
          <div className="flex gap-2">
            {workflow && (
              <WorkflowActions
                workflow={workflow}
                onSuccessfullyDeleted={() => navigate("/agents")}
              />
            )}
            {isCloud ? (
              <Button asChild variant="secondary">
                <Link to={buildWorkflowAnalyticsPath(workflowPermanentId)}>
                  <BarChartIcon className="mr-2 size-4" />
                  Analytics
                </Link>
              </Button>
            ) : null}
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
        <WorkflowReliabilityPanel workflowPermanentId={workflowPermanentId} />
      </header>
      <div className="space-y-4">
        <header>
          <h1 className="text-2xl">Past Runs</h1>
        </header>
        {!isLoading &&
        workflowRuns?.length === 0 &&
        statusFilters.length === 0 &&
        tagTerms.length === 0 &&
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
              <div className="flex flex-wrap items-center gap-2">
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
                  className="w-48 lg:w-72"
                />
                {taggingEnabled ? (
                  <TagFilterControl
                    tagKeys={tagFilterKeys}
                    labelSuggestions={runTagSuggestions?.labels}
                    valueSuggestionsByKey={runTagSuggestions?.valuesByKey}
                    value={tagTerms}
                    onChange={writeTagsParam}
                    colors={tagColors}
                  />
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
              <div className="flex flex-wrap items-center gap-2">
                {WorkflowRunsFilterControls && !filteringByRunIds ? (
                  <WorkflowRunsFilterControls />
                ) : null}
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
              </div>
            </div>
            <div className="overflow-hidden rounded-lg border border-border">
              <Table className="min-w-[960px]">
                <TableHeader>
                  <TableRow className="group/header">
                    {showCheckbox && (
                      <SelectionHeaderCheckboxCell
                        allSelected={allSelected}
                        someSelected={someSelected}
                        hasSelection={selectedRuns.length > 0}
                        onToggleAll={toggleSelectAll}
                        ariaLabel="Select all runs"
                        className="w-10"
                      />
                    )}
                    <TableHead className="w-[20%]">ID</TableHead>
                    <TableHead className="w-[20%]">Status</TableHead>
                    <TableHead className="w-[20%]">Created At</TableHead>
                    <TableHead className="w-[20%]">Duration</TableHead>
                    <TableHead className="w-[20%] text-right">
                      Actions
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
                    workflowRuns?.map((workflowRun) => {
                      const workflowRunId = workflowRun.workflow_run_id ?? "";

                      const isExpanded = expandedRows.has(
                        workflowRun.workflow_run_id,
                      );

                      const runTags = runTagsMap[workflowRun.workflow_run_id];
                      const selectableIndex =
                        selectableIndexById.get(workflowRun.workflow_run_id) ??
                        -1;
                      const isRowSelected = isSelected(
                        workflowRun.workflow_run_id,
                      );
                      const runPath = workflowRunDetailPath(
                        workflowRun.workflow_run_id,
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
                            />
                          )}
                          <TableCell className="font-mono text-xs text-muted-foreground">
                            <div className="flex min-w-0 items-center gap-2">
                              <span className="min-w-0 truncate">
                                {workflowRunId}
                              </span>
                              {workflowRun.ember_session_id ? (
                                <span className="shrink-0 font-sans">
                                  via Ember
                                </span>
                              ) : null}
                              {taggingEnabled && runTags?.length ? (
                                <TagChipList
                                  tags={runTags}
                                  descriptions={tagDescriptions}
                                  colors={tagColors}
                                  maxVisible={2}
                                  hideSystemTags
                                  compact
                                  className="shrink-0 font-sans"
                                />
                              ) : null}
                            </div>
                          </TableCell>
                          <TableCell>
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
                                  (runHealMap[workflowRun.workflow_run_id]
                                    ?.blocks_outcome_risk?.length ?? 0) > 0
                                }
                              />
                            </div>
                          </TableCell>
                          <TableCell
                            className="text-muted-foreground"
                            title={basicTimeFormat(workflowRun.created_at)}
                          >
                            {compactLocalDateTime(workflowRun.created_at)}
                          </TableCell>
                          <TableCell className="tabular-nums text-muted-foreground">
                            {formatExecutionTime(
                              workflowRun.started_at ?? workflowRun.created_at,
                              workflowRun.finished_at,
                            ) ?? "-"}
                          </TableCell>
                          <TableCell>
                            <div className="flex justify-end gap-2">
                              <TooltipProvider>
                                <Tooltip>
                                  <TooltipTrigger asChild>
                                    <Button
                                      size="icon"
                                      variant="ghost"
                                      aria-label={
                                        isExpanded
                                          ? "Hide inputs"
                                          : "Show inputs"
                                      }
                                      onClick={(event) => {
                                        event.stopPropagation();
                                        toggleParametersExpanded(
                                          workflowRun.workflow_run_id,
                                        );
                                      }}
                                      className={cn(
                                        isExpanded
                                          ? "text-blue-700 dark:text-blue-400"
                                          : "text-muted-foreground hover:text-foreground",
                                      )}
                                    >
                                      <MixerHorizontalIcon className="h-4 w-4" />
                                    </Button>
                                  </TooltipTrigger>
                                  <TooltipContent>
                                    {isExpanded ? "Hide Inputs" : "Show Inputs"}
                                  </TooltipContent>
                                </Tooltip>
                              </TooltipProvider>
                              {kebab}
                            </div>
                          </TableCell>
                        </TableRow>
                      );

                      return (
                        <React.Fragment key={workflowRun.workflow_run_id}>
                          <RunRowActions
                            runId={workflowRun.workflow_run_id}
                            runPath={runPath}
                            taggable={taggingEnabled}
                            currentTags={runTags ?? []}
                            tagKeys={tagFilterKeys}
                            labelSuggestions={runTagSuggestions?.labels ?? []}
                            valueSuggestionsByKey={
                              runTagSuggestions?.valuesByKey
                            }
                            selectedCount={selectedRuns.length}
                            onNavigate={navigate}
                          >
                            {mainRow}
                          </RunRowActions>
                          {/* Expanded parameters section */}
                          {isExpanded && (
                            <TableRow
                              key={`${workflowRun.workflow_run_id}-params`}
                            >
                              <TableCell
                                colSpan={columnCount}
                                className="bg-slate-50 dark:bg-slate-900/50"
                              >
                                <WorkflowRunParameters
                                  workflowPermanentId={workflowPermanentId}
                                  workflowRunId={workflowRun.workflow_run_id}
                                  workflow={workflow}
                                  searchQuery={debouncedSearch}
                                  keywordMatchesParameter={matchesParameter}
                                />
                              </TableCell>
                            </TableRow>
                          )}
                        </React.Fragment>
                      );
                    })
                  )}
                </TableBody>
              </Table>
              {taggingEnabled && selectedRuns.length > 0 ? (
                <RunBulkActionBar
                  selectedRunIds={selectedRuns.map(
                    (run) => run.workflow_run_id,
                  )}
                  runTagsMap={runTagsMap}
                  tagKeys={tagFilterKeys}
                  labelSuggestions={runTagSuggestions?.labels ?? []}
                  valueSuggestionsByKey={runTagSuggestions?.valuesByKey}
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
              <div className="relative flex flex-col items-center gap-2 px-3 py-3 sm:block">
                <div className="flex items-center gap-2 text-sm sm:absolute sm:left-3 sm:top-1/2 sm:-translate-y-1/2">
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
              </div>
            </div>
          </>
        )}
      </div>
    </div>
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
