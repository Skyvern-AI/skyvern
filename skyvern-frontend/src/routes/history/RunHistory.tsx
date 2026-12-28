import {
  DotFilledIcon,
  ExclamationTriangleIcon,
  RocketIcon,
} from "@radix-ui/react-icons";

import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Tip } from "@/components/Tip";
import {
  TaskRunListItem,
  TaskRunType,
  TriggerType,
  WorkflowRunStatusApiResponse,
} from "@/api/types";
import { StatusBadge } from "@/components/StatusBadge";
import {
  PhoneCard,
  PhoneCardIcon,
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
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import { WorkflowRunAttemptChip } from "@/components/WorkflowRunAttemptChip";
import { StatusFilterDropdown } from "@/components/StatusFilterDropdown";
import { AgentFilterDropdown } from "@/components/AgentFilterDropdown";
import {
  RunTypeFilterDropdown,
  RunTypeGroup,
  runTypeGroupToRunTypes,
} from "@/components/RunTypeFilterDropdown";
import { TriggerTypeBadge } from "@/components/TriggerTypeBadge";
import { SimplePagination } from "@/components/ui/pagination";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableMessageRow,
  TableRow,
} from "@/components/ui/table";
import { useRunsQuery } from "@/hooks/useRunsQuery";
import type { RunsListFilters } from "@/hooks/runsListParams";
import { useRunsTotal } from "@/hooks/useRunsTotal";
import { PaginationRange } from "@/components/PaginationRange";
import {
  basicLocalTimeFormat,
  basicTimeFormat,
  compactLocalDateTime,
  formatExecutionTime,
} from "@/util/timeFormat";
import { cn, parsePageParam } from "@/util/utils";
import { useQuery } from "@tanstack/react-query";
import React, { useMemo, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { getClient } from "@/api/AxiosClient";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import {
  useUrlTagFilter,
  useWorkflowTaggingEnabled,
} from "@/hooks/useWorkflowTaggingEnabled";
import { useDebounce } from "use-debounce";
import { Button } from "@/components/ui/button";
import { useGlobalWorkflowsQuery } from "@/routes/workflows/hooks/useGlobalWorkflowsQuery";
import { TableSearchInput } from "@/components/TableSearchInput";
import { useKeywordSearch } from "@/routes/workflows/hooks/useKeywordSearch";
import { useParameterExpansion } from "@/routes/workflows/hooks/useParameterExpansion";
import { ParameterDisplayInline } from "@/routes/workflows/components/ParameterDisplayInline";
import { HighlightText } from "@/routes/workflows/components/HighlightText";
import { WorkflowCreatorLabel } from "@/routes/workflows/components/WorkflowCreatorLabel";
import {
  EMBER_RUN_CREATOR,
  useCreatorColumnEnabled,
} from "@/store/WorkflowCreatorContext";
import { useOnboardingStateOptional } from "@/store/onboarding/useOnboardingState";
import { OnboardingEmptyState } from "@/components/onboarding/OnboardingEmptyState";
import { usePostHogFeatureFlagVariantKey as useFeatureFlagVariantKey } from "@/hooks/usePostHogFeatureFlag";
import { EXPERIMENT, isABVariant } from "@/util/onboarding/experimentConfig";
import { useRunTagsBatchQuery } from "@/routes/tasks/hooks/useRunTagsBatchQuery";
import { useRunsHealSummaryBatchQuery } from "@/routes/workflows/hooks/useRunsHealSummaryBatchQuery";
import { RunOutcomeRiskMarker } from "@/routes/workflows/workflowRun/RunOutcomeRiskMarker";
import { neverStartedReason } from "@/routes/workflows/workflowRun/failureReasonFormat";
import { useRunTagSuggestionsQuery } from "@/routes/tasks/hooks/useRunTagSuggestionsQuery";
import { useTagKeysQuery } from "@/routes/workflows/hooks/useTagKeysQuery";
import { useTagValuesQuery } from "@/routes/workflows/hooks/useTagValuesQuery";
import { TagChipList } from "@/routes/workflows/components/tagging/TagChipList";
import { TagFilterControl } from "@/routes/workflows/components/tagging/TagFilterControl";
import { useRunTagFilterParam } from "@/routes/workflows/hooks/useRunTagFilterParam";
import { RUN_HISTORY_SEARCH_FIELDS_HINT } from "@/util/runSearch";
import {
  SelectionCheckboxCell,
  SelectionHeaderCheckboxCell,
} from "@/components/SelectionCheckbox";
import { useRowSelection } from "@/hooks/useRowSelection";
import { RunBulkActionBar } from "@/routes/runs/RunBulkActionBar";
import { RunRowActions } from "@/routes/runs/RunRowActions";
import {
  isKnownStatus,
  parseStatusParam,
} from "@/routes/runs/statusFilterParam";

const runTypeGroupValues = new Set<string>(Object.values(RunTypeGroup));

function parseRunTypeParam(raw: string | null): Array<RunTypeGroup> {
  if (!raw) {
    return [];
  }
  const seen = new Set<RunTypeGroup>();
  const out: Array<RunTypeGroup> = [];
  for (const token of raw.split(",")) {
    const trimmed = token.trim();
    if (!runTypeGroupValues.has(trimmed)) {
      continue;
    }
    const group = trimmed as RunTypeGroup;
    if (seen.has(group)) {
      continue;
    }
    seen.add(group);
    out.push(group);
  }
  return out;
}

function parseAgentParam(raw: string | null): Array<string> {
  if (!raw) {
    return [];
  }
  return [
    ...new Set(
      raw
        .split(",")
        .map((token) => token.trim())
        .filter(Boolean),
    ),
  ];
}

// Scheduled workflow runs carry a deterministic `wr_sched_<hash>` id prefix.
function inferTriggerType(run: TaskRunListItem): TriggerType | null {
  if (run.trigger_type) {
    return run.trigger_type;
  }
  if (
    run.task_run_type === TaskRunType.WorkflowRun &&
    run.run_id.startsWith("wr_sched_")
  ) {
    return TriggerType.Scheduled;
  }
  return null;
}

function getRunNavigationPath(run: TaskRunListItem): string {
  switch (run.task_run_type) {
    case TaskRunType.WorkflowRun:
      return `/runs/${run.run_id}`;
    case TaskRunType.TaskV2:
      return `/runs/${run.run_id}`;
    case TaskRunType.TaskV1:
    case TaskRunType.OpenaiCua:
    case TaskRunType.AnthropicCua:
    case TaskRunType.UiTars:
      return `/tasks/${run.run_id}/actions`;
    default:
      return `/runs/${run.run_id}`;
  }
}

// Rerun exists only for the task family served by /tasks/create/retry.
function getRerunPath(run: TaskRunListItem): string | null {
  switch (run.task_run_type) {
    case TaskRunType.TaskV1:
    case TaskRunType.OpenaiCua:
    case TaskRunType.AnthropicCua:
    case TaskRunType.UiTars:
      return `/tasks/create/retry/${run.run_id}`;
    default:
      return null;
  }
}

const HIDE_EMBER_TESTS_PARAM = "hide_ember_tests";

function RunHistory() {
  const showCreator = useCreatorColumnEnabled();
  const onboarding = useOnboardingStateOptional();
  const isNewUser = onboarding?.isNewUser ?? false;
  const onboardingState = onboarding?.state ?? null;
  const onboardingFlag = useFeatureFlagVariantKey(EXPERIMENT.flagKey);
  const [searchParams, setSearchParams] = useSearchParams();
  const page = parsePageParam(searchParams.get("page"));
  const itemsPerPage = searchParams.get("page_size")
    ? Number(searchParams.get("page_size"))
    : 10;
  const agentFilters = useMemo(() => {
    const filters = parseAgentParam(searchParams.get("agent"));
    const legacyFilter = searchParams.get("workflow_permanent_id")?.trim();
    if (legacyFilter && !filters.includes(legacyFilter)) {
      filters.push(legacyFilter);
    }
    return filters;
  }, [searchParams]);
  const workflowPermanentIds =
    agentFilters.length > 0 ? agentFilters : undefined;
  const statusFilters = useMemo(
    () => parseStatusParam(searchParams.get("status")),
    [searchParams],
  );
  // Deep-linked from elsewhere (e.g. a future failure-category ranking surface); an
  // empty/missing value is simply "no filter", same as every other param here.
  const failureCategory =
    searchParams.get("failure_category")?.trim() || undefined;
  const hideEmberTests = searchParams.get(HIDE_EMBER_TESTS_PARAM) === "true";
  const runTypeGroups = useMemo(
    () => parseRunTypeParam(searchParams.get("run_type")),
    [searchParams],
  );
  const runTypeFilters = useMemo(
    () => runTypeGroups.flatMap((group) => runTypeGroupToRunTypes[group]),
    [runTypeGroups],
  );
  const { tagTerms, tagsParam, writeTagsParam } = useRunTagFilterParam(
    searchParams,
    setSearchParams,
  );
  const taggingEnabled = useWorkflowTaggingEnabled();
  // A stale ?tags= URL param would 403 the request when tagging is off.
  const { tags: urlTags, hold: holdForTaggingFlag } =
    useUrlTagFilter(tagsParam);
  const effectiveTagsParam = urlTags || undefined;
  const [search, setSearch] = useState("");
  const [debouncedSearch] = useDebounce(search, 500);

  // The /runs search_key requires min 3 chars (trigram index); shorter queries 422.
  const trimmedSearch = debouncedSearch.trim();
  const textSearch = trimmedSearch.length >= 3 ? trimmedSearch : "";

  const runsListFilters: RunsListFilters = {
    statusFilters,
    runTypeFilters,
    search: textSearch,
    tags: effectiveTagsParam,
    workflowPermanentIds,
    failureCategory,
    excludeEmberRuns: hideEmberTests,
  };

  const {
    data: runs,
    isFetching,
    isError,
    refetch,
  } = useRunsQuery({
    page,
    pageSize: itemsPerPage,
    ...runsListFilters,
    enabled: !holdForTaggingFlag,
  });
  const navigate = useNavigate();

  const { data: nextPageRuns } = useRunsQuery({
    page: page + 1,
    pageSize: itemsPerPage,
    ...runsListFilters,
    enabled: !holdForTaggingFlag && runs?.length === itemsPerPage,
  });
  const runsTotal = useRunsTotal({
    ...runsListFilters,
    enabled: !holdForTaggingFlag,
  });

  const isNextDisabled =
    isFetching || !nextPageRuns || nextPageRuns.length === 0;

  const runIds = useMemo(
    () =>
      (runs ?? [])
        .filter((run) => run.task_run_type === TaskRunType.WorkflowRun)
        .map((run) => run.run_id),
    [runs],
  );
  const { data: runTagsMap = {} } = useRunTagsBatchQuery(runIds, {
    enabled: taggingEnabled,
  });
  const { data: runHealMap = {} } = useRunsHealSummaryBatchQuery(runIds);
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
  const selectableRuns = useMemo(
    () =>
      taggingEnabled
        ? (runs ?? []).filter(
            (run) => run.task_run_type === TaskRunType.WorkflowRun,
          )
        : [],
    [runs, taggingEnabled],
  );
  const showCheckbox = selectableRuns.length > 0;
  const columnCount = 6 + (showCheckbox ? 1 : 0) + (showCreator ? 1 : 0);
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
    getId: (run) => run.run_id,
    resetKey: JSON.stringify([
      page,
      statusFilters,
      runTypeGroups,
      tagsParam,
      agentFilters,
      textSearch,
      taggingEnabled,
      failureCategory,
      hideEmberTests,
    ]),
    anchorResetKey: itemsPerPage,
  });

  const { matchesParameter } = useKeywordSearch(debouncedSearch);
  const { expandedRows, toggleExpanded: toggleParametersExpanded } =
    useParameterExpansion();

  function handleNavigate(event: React.MouseEvent, path: string) {
    if (event.ctrlKey || event.metaKey) {
      window.open(
        window.location.origin + path,
        "_blank",
        "noopener,noreferrer",
      );
    } else {
      navigate(path);
    }
  }

  function setParamPatch(patch: Record<string, string>) {
    const params = new URLSearchParams(searchParams);
    Object.entries(patch).forEach(([k, v]) => params.set(k, v));
    setSearchParams(params, { replace: true });
  }

  const displayTableBody = () => {
    // Show loading skeleton
    if (isFetching || holdForTaggingFlag) {
      return Array.from({ length: 10 }).map((_, index) => (
        <TableRow key={`row-${index}`}>
          <TableCell colSpan={columnCount}>
            <Skeleton className="h-4 w-full" />
          </TableCell>
        </TableRow>
      ));
    }

    // Failed to load runs
    if (isError) {
      return (
        <TableMessageRow colSpan={columnCount}>
          <div className="flex items-center justify-center gap-3">
            <span>Failed to load runs.</span>
            <Button
              variant="secondary"
              size="sm"
              onClick={() => {
                refetch();
              }}
            >
              Retry
            </Button>
          </div>
        </TableMessageRow>
      );
    }

    // No runs found
    if (runs?.length === 0) {
      return (
        <TableMessageRow colSpan={columnCount}>No runs found</TableMessageRow>
      );
    }

    return runs?.map((run, index) => {
      const executionTime = formatExecutionTime(
        run.started_at ?? run.created_at,
        run.finished_at,
      );
      const isWorkflowRun = run.task_run_type === TaskRunType.WorkflowRun;
      const isExpanded = isWorkflowRun && expandedRows.has(run.run_id);
      const navPath = getRunNavigationPath(run);
      const triggerType = inferTriggerType(run);
      const reason = neverStartedReason(run);
      const runTags = runTagsMap[run.run_id];
      const selectableIndex = selectableIndexById.get(run.run_id) ?? -1;
      const isRowSelected = isSelected(run.run_id);
      const taggable = taggingEnabled && isWorkflowRun;

      // Without a Created by column (no member directory), the row itself marks an Ember run.
      const showEmberMarker =
        !showCreator && run.created_by === EMBER_RUN_CREATOR;

      const titleContent =
        triggerType || run.workflow_deleted || showEmberMarker ? (
          <div className="flex items-center gap-2">
            {triggerType && <TriggerTypeBadge triggerType={triggerType} />}
            {showEmberMarker && (
              <span className="shrink-0 text-muted-foreground">via Ember</span>
            )}
            {run.workflow_deleted && (
              <Tip content="Source agent deleted">
                <ExclamationTriangleIcon className="text-amber-400" />
              </Tip>
            )}
            <span
              className={cn(
                run.workflow_deleted && "text-neutral-600 dark:text-slate-400",
                "truncate",
              )}
            >
              {run.title ?? ""}
            </span>
          </div>
        ) : (
          (run.title ?? "")
        );

      const phoneCard = (kebab: React.ReactNode) => (
        <PhoneCard
          to={navPath}
          data-hint={index === 0 ? "run-recording" : undefined}
          leading={
            isKnownStatus(run.status) ? (
              <PhoneStatusIcon status={run.status} />
            ) : (
              <PhoneCardIcon>
                <DotFilledIcon className="size-[18px]" />
              </PhoneCardIcon>
            )
          }
          title={run.title ?? "Untitled run"}
          selection={
            selectableIndex < 0
              ? undefined
              : {
                  active: selectedRuns.length > 0,
                  selected: isRowSelected,
                  onToggle: () => handleSelect(selectableIndex, false),
                  label: `Select ${run.title ?? run.run_id}`,
                }
          }
          trailing={kebab}
        >
          <PhoneCardMeta>
            <span className="font-medium text-foreground/80">
              {phoneStatusLabel(run.status)}
            </span>
            <span>{compactLocalDateTime(run.created_at)}</span>
            {run.finished_at ? <span>{executionTime}</span> : null}
          </PhoneCardMeta>
          {reason ? (
            <div className="line-clamp-2 [overflow-wrap:anywhere]">
              {reason}
            </div>
          ) : null}
          {showCreator && (
            <WorkflowCreatorLabel
              createdBy={run.created_by}
              requestedBy={run.requested_by}
            />
          )}
          <div className="flex flex-wrap items-center gap-1.5 empty:hidden">
            {triggerType && triggerType !== TriggerType.Manual && (
              <TriggerTypeBadge triggerType={triggerType} />
            )}
            {showEmberMarker && <span>via Ember</span>}
            {run.workflow_deleted && <span>Agent deleted</span>}
            <WorkflowRunAttemptChip
              attempt={run.attempt}
              retryPending={run.retry_pending}
              nextAttemptAt={run.next_attempt_at}
            />
            <RunOutcomeRiskMarker
              outcomeRisk={
                (runHealMap[run.run_id]?.blocks_outcome_risk?.length ?? 0) > 0
              }
            />
            {taggingEnabled && runTags && runTags.length > 0 ? (
              <TagChipList
                tags={runTags}
                descriptions={tagDescriptions}
                colors={tagColors}
                maxVisible={2}
                hideSystemTags
                compact
              />
            ) : null}
          </div>
        </PhoneCard>
      );

      const mainRow = (kebab: React.ReactNode) => (
        <TableRow
          className="group/row cursor-pointer select-none"
          data-state={isRowSelected ? "selected" : undefined}
          data-hint={index === 0 ? "run-recording" : undefined}
          onClick={(event) => {
            handleNavigate(event, navPath);
          }}
        >
          {showCheckbox &&
            (taggable ? (
              <SelectionCheckboxCell
                index={selectableIndex}
                checked={isRowSelected}
                hasSelection={selectedRuns.length > 0}
                onSelect={handleSelect}
                ariaLabel={`Select ${run.title ?? run.run_id}`}
              />
            ) : (
              <TableCell />
            ))}
          <TableCell className="max-w-0 truncate" title={run.run_id}>
            <HighlightText text={run.run_id} query={textSearch} />
          </TableCell>
          <TableCell
            className="max-w-0 truncate"
            title={run.title ?? undefined}
          >
            <div className="flex min-w-0 flex-col gap-1">
              <div className="min-w-0 truncate">{titleContent}</div>
              {taggingEnabled && runTags && runTags.length > 0 ? (
                <TagChipList
                  tags={runTags}
                  descriptions={tagDescriptions}
                  colors={tagColors}
                  maxVisible={2}
                  hideSystemTags
                  compact
                />
              ) : null}
            </div>
          </TableCell>
          <TableCell>
            <div className="flex flex-wrap items-center gap-1.5">
              {isKnownStatus(run.status) ? (
                <StatusBadge status={run.status} />
              ) : (
                <span className="text-sm text-neutral-600 dark:text-slate-400">
                  {run.status}
                </span>
              )}
              <WorkflowRunAttemptChip
                attempt={run.attempt}
                retryPending={run.retry_pending}
                nextAttemptAt={run.next_attempt_at}
              />
              <RunOutcomeRiskMarker
                outcomeRisk={
                  (runHealMap[run.run_id]?.blocks_outcome_risk?.length ?? 0) > 0
                }
              />
            </div>
            {reason ? (
              <div
                className="mt-1 truncate text-xs text-muted-foreground"
                title={reason}
              >
                {reason}
              </div>
            ) : null}
          </TableCell>
          {showCreator && (
            <TableCell className="max-w-0">
              <WorkflowCreatorLabel
                createdBy={run.created_by}
                requestedBy={run.requested_by}
              />
            </TableCell>
          )}
          <TableCell
            className="max-w-0 truncate"
            title={basicTimeFormat(run.created_at)}
          >
            {basicLocalTimeFormat(run.created_at)}
          </TableCell>
          <TableCell className="text-neutral-600 dark:text-slate-400">
            {executionTime}
          </TableCell>
          <TableCell>
            <div className="flex justify-end gap-0.5">{kebab}</div>
          </TableCell>
        </TableRow>
      );

      const expandedParameters =
        isExpanded && run.workflow_permanent_id ? (
          <WorkflowRunParametersInline
            workflowPermanentId={run.workflow_permanent_id}
            workflowRunId={run.run_id}
            searchQuery={debouncedSearch}
            keywordMatchesParameter={matchesParameter}
          />
        ) : null;

      return (
        <React.Fragment key={run.task_run_id}>
          <RunRowActions
            runId={run.run_id}
            runPath={navPath}
            rerunPath={getRerunPath(run)}
            taggable={taggable}
            currentTags={runTags ?? []}
            tagKeys={tagFilterKeys}
            labelSuggestions={runTagSuggestions?.labels ?? []}
            valueSuggestionsByKey={runTagSuggestions?.valuesByKey}
            selectedCount={selectedRuns.length}
            inputsToggle={
              isWorkflowRun
                ? {
                    expanded: isExpanded,
                    onToggle: () => toggleParametersExpanded(run.run_id),
                  }
                : undefined
            }
            onNavigate={navigate}
          >
            {isPhone ? phoneCard : mainRow}
          </RunRowActions>
          {expandedParameters &&
            (isPhone ? (
              <PhoneListPanel>{expandedParameters}</PhoneListPanel>
            ) : (
              <TableRow key={`${run.run_id}-params`}>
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
  };

  const hasActiveFilters =
    statusFilters.length > 0 ||
    runTypeGroups.length > 0 ||
    tagTerms.length > 0 ||
    !!textSearch ||
    agentFilters.length > 0 ||
    !!failureCategory ||
    hideEmberTests;
  const showOnboardingEmpty =
    !isFetching &&
    runs?.length === 0 &&
    !hasActiveFilters &&
    isNewUser &&
    onboardingState?.first_run_at === null &&
    isABVariant(onboardingFlag);

  return (
    <div className="space-y-4">
      <header>
        <h1 className="text-2xl max-md:font-semibold max-md:leading-[2.75rem]">
          Run History
        </h1>
      </header>
      {showOnboardingEmpty ? (
        <div className="rounded-lg border">
          <OnboardingEmptyState
            surface="runs"
            icon={<RocketIcon className="h-6 w-6" />}
            title="Your run history will appear here"
            description="Every time you run a workflow, the result shows up on this page. Create your first workflow to get started."
            primaryAction={{
              label: "Create your first workflow",
              onClick: () => navigate("/agents"),
            }}
            secondaryAction={{
              label: "Browse templates",
              onClick: () => navigate("/agents"),
            }}
          />
        </div>
      ) : (
        <>
          <div className="flex flex-wrap items-center justify-between gap-4 gap-y-2">
            <div className="flex flex-wrap items-center gap-2 max-md:w-full">
              <TableSearchInput
                value={search}
                onChange={(value) => {
                  setSearch(value);
                  const params = new URLSearchParams(searchParams);
                  params.set("page", "1");
                  setSearchParams(params, { replace: true });
                }}
                placeholder="Search by run ID, input, credential..."
                title={RUN_HISTORY_SEARCH_FIELDS_HINT}
                className="w-full md:w-48 lg:w-72"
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
            </div>
            <div
              className={cn(
                "flex flex-wrap items-center gap-2",
                PHONE_FILTER_ROW,
              )}
            >
              <AgentFilterDropdown
                values={agentFilters}
                onChange={(filters) => {
                  const params = new URLSearchParams(searchParams);
                  if (filters.length === 0) {
                    params.delete("agent");
                  } else {
                    params.set("agent", filters.join(","));
                  }
                  params.delete("workflow_permanent_id");
                  params.set("page", "1");
                  setSearchParams(params, { replace: true });
                }}
              />
              <RunTypeFilterDropdown
                values={runTypeGroups}
                onChange={(groups) => {
                  const params = new URLSearchParams(searchParams);
                  if (groups.length === 0) {
                    params.delete("run_type");
                  } else {
                    params.set("run_type", groups.join(","));
                  }
                  params.set("page", "1");
                  setSearchParams(params, { replace: true });
                }}
              />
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
              <div className="flex items-center gap-2 pl-1">
                <Switch
                  id="hide-ember-tests"
                  checked={hideEmberTests}
                  onCheckedChange={(checked) => {
                    const params = new URLSearchParams(searchParams);
                    if (checked) {
                      params.set(HIDE_EMBER_TESTS_PARAM, "true");
                    } else {
                      params.delete(HIDE_EMBER_TESTS_PARAM);
                    }
                    params.set("page", "1");
                    setSearchParams(params, { replace: true });
                  }}
                />
                <Label
                  htmlFor="hide-ember-tests"
                  className="cursor-pointer whitespace-nowrap text-sm font-normal"
                >
                  Hide Ember tests
                </Label>
              </div>
            </div>
          </div>
          <div>
            {isPhone ? (
              isFetching || holdForTaggingFlag ? (
                <PhoneListSkeleton />
              ) : isError ? (
                <PhoneListMessage>
                  <div className="flex flex-col items-center gap-3">
                    <span>Failed to load runs.</span>
                    <Button variant="secondary" onClick={() => refetch()}>
                      Retry
                    </Button>
                  </div>
                </PhoneListMessage>
              ) : runs?.length === 0 ? (
                <PhoneListMessage>No runs found</PhoneListMessage>
              ) : (
                <PhoneList>{displayTableBody()}</PhoneList>
              )
            ) : (
              <Table className="min-w-[960px] table-fixed">
                <TableHeader>
                  <TableRow className="group/header">
                    {showCheckbox && (
                      <SelectionHeaderCheckboxCell
                        allSelected={allSelected}
                        someSelected={someSelected}
                        hasSelection={selectedRuns.length > 0}
                        onToggleAll={toggleSelectAll}
                        ariaLabel="Select all workflow runs"
                        className="w-10"
                      />
                    )}
                    <TableHead className={showCreator ? "w-[18%]" : "w-[20%]"}>
                      Run ID
                    </TableHead>
                    <TableHead className={showCreator ? "w-[18%]" : "w-[20%]"}>
                      Detail
                    </TableHead>
                    <TableHead className={showCreator ? "w-[14%]" : "w-[16%]"}>
                      Status
                    </TableHead>
                    {showCreator && (
                      <TableHead className="w-[13%]">Created by</TableHead>
                    )}
                    <TableHead className={showCreator ? "w-[21%]" : "w-[27%]"}>
                      Created at
                    </TableHead>
                    <TableHead className="w-[8%]">Duration</TableHead>
                    <TableHead className="w-[8%]"></TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>{displayTableBody()}</TableBody>
              </Table>
            )}
            {taggingEnabled && selectedRuns.length > 0 ? (
              <RunBulkActionBar
                selectedRunIds={selectedRuns.map((run) => run.run_id)}
                runTagsMap={runTagsMap}
                tagKeys={tagFilterKeys}
                labelSuggestions={runTagSuggestions?.labels ?? []}
                valueSuggestionsByKey={runTagSuggestions?.valuesByKey}
                onSelectAll={allSelected ? undefined : toggleSelectAll}
                onClearSelection={clearSelection}
              />
            ) : null}
            <div
              className={cn(
                "relative flex flex-col items-center gap-2 px-3 py-3 sm:block",
                page === 1 && isNextDisabled && "max-md:hidden",
              )}
            >
              <div className="flex items-center gap-2 text-sm max-md:hidden sm:absolute sm:left-3 sm:top-3 md:top-1/2 md:-translate-y-1/2">
                <span className="text-neutral-600 dark:text-slate-400">
                  Items per page
                </span>
                <Select
                  value={String(itemsPerPage)}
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
                    <SelectItem value="5">5</SelectItem>
                    <SelectItem value="10">10</SelectItem>
                    <SelectItem value="20">20</SelectItem>
                    <SelectItem value="50">50</SelectItem>
                  </SelectContent>
                </Select>
              </div>
              <SimplePagination
                className="pt-0"
                page={page}
                hasNext={!isNextDisabled}
                onPageChange={(nextPage) =>
                  setParamPatch({ page: String(nextPage) })
                }
              />
              <PaginationRange
                page={page}
                pageSize={itemsPerPage}
                rowCount={runs?.length}
                total={runsTotal.total}
                onMismatch={runsTotal.refetch}
                className="text-neutral-600 dark:text-slate-400"
              />
            </div>
          </div>
        </>
      )}
    </div>
  );
}

type WorkflowRunParametersInlineProps = {
  workflowPermanentId: string;
  workflowRunId: string;
  searchQuery: string;
  keywordMatchesParameter: (parameter: {
    key: string;
    value: unknown;
    description?: string | null;
  }) => boolean;
};

function WorkflowRunParametersInline({
  workflowPermanentId,
  workflowRunId,
  searchQuery,
  keywordMatchesParameter,
}: Readonly<WorkflowRunParametersInlineProps>) {
  const { data: globalWorkflows } = useGlobalWorkflowsQuery();
  const credentialGetter = useCredentialGetter();

  const { data: run, isLoading } = useQuery<WorkflowRunStatusApiResponse>({
    queryKey: [
      "workflowRun",
      workflowPermanentId,
      workflowRunId,
      "params-inline",
    ],
    queryFn: async ({ signal }) => {
      const client = await getClient(credentialGetter);
      const params = new URLSearchParams();
      const isGlobalWorkflow = globalWorkflows?.some(
        (workflow) => workflow.workflow_permanent_id === workflowPermanentId,
      );
      if (isGlobalWorkflow) {
        params.set("template", "true");
      }
      return client
        .get(`/workflows/${workflowPermanentId}/runs/${workflowRunId}`, {
          params,
          signal,
        })
        .then((r) => r.data);
    },
    enabled: !!workflowPermanentId && !!workflowRunId && !!globalWorkflows,
  });

  if (isLoading) {
    return (
      <div className="ml-8 py-4">
        <Skeleton className="h-20 w-full" />
      </div>
    );
  }

  const hasParameters =
    run?.parameters && Object.keys(run.parameters).length > 0;
  const hasExtraHeaders =
    run?.extra_http_headers && Object.keys(run.extra_http_headers).length > 0;

  if (!hasParameters && !hasExtraHeaders) {
    return (
      <div className="ml-8 py-4 text-sm text-neutral-600 dark:text-slate-400">
        No inputs for this run
      </div>
    );
  }

  const parameterItems = hasParameters
    ? Object.entries(run.parameters).map(([key, value]) => ({
        key,
        value,
        description: null,
      }))
    : [];

  const headerItems =
    hasExtraHeaders && run.extra_http_headers
      ? Object.entries(run.extra_http_headers).map(([key, value]) => ({
          key,
          value,
          description: null,
        }))
      : [];

  return (
    <div className="space-y-4">
      {hasParameters && (
        <ParameterDisplayInline
          title="Run Inputs"
          parameters={parameterItems}
          searchQuery={searchQuery}
          keywordMatchesParameter={keywordMatchesParameter}
          showDescription={false}
        />
      )}
      {hasExtraHeaders && (
        <ParameterDisplayInline
          title="Extra HTTP Headers"
          parameters={headerItems}
          searchQuery={searchQuery}
          keywordMatchesParameter={keywordMatchesParameter}
          showDescription={false}
        />
      )}
    </div>
  );
}

export { RunHistory };
