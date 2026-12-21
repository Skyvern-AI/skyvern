import { useMemo, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { useDebounce } from "use-debounce";
import { getErrorDetail } from "@/util/getErrorDetail";
import {
  CalendarIcon,
  CheckCircledIcon,
  ChevronDownIcon,
  CopyIcon,
  DotsHorizontalIcon,
  ExclamationTriangleIcon,
  PauseIcon,
  PlayIcon,
  PlusIcon,
  ReloadIcon,
  TrashIcon,
} from "@radix-ui/react-icons";
import { Tip } from "@/components/Tip";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import {
  Pagination,
  PaginationContent,
  PaginationItem,
  PaginationLink,
  PaginationNext,
  PaginationPrevious,
} from "@/components/ui/pagination";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { useQueryClient } from "@tanstack/react-query";
import { toast } from "@/components/ui/use-toast";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { SelectionBar } from "@/components/SelectionBar";
import {
  SelectionCheckboxCell,
  SelectionHeaderCheckboxCell,
} from "@/components/SelectionCheckbox";
import { useRowSelection } from "@/hooks/useRowSelection";
import { bulkResultToast } from "@/util/bulkResultToast";
import {
  BULK_CONCURRENCY_LIMIT,
  runWithConcurrency,
} from "@/util/runWithConcurrency";
import { TableSearchInput } from "@/components/TableSearchInput";
import { Pill } from "@/components/StatusBadge";
import { getClient } from "@/api/AxiosClient";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { useOrganizationSchedulesQuery } from "./useOrganizationSchedulesQuery";
import {
  useDeleteOrgScheduleMutation,
  useDisableScheduleMutation,
  useDuplicateScheduleMutation,
  useEnableScheduleMutation,
} from "./useScheduleActions";
import {
  buildDuplicateSchedulePayload,
  cronBelowMinInterval,
  describeCadence,
} from "@/routes/workflows/editor/panels/schedulePanel/scheduleCadence";
import { useIsBelowMd } from "@/hooks/useIsBelowMd";
import {
  PhoneCard,
  PhoneCardIcon,
  PhoneList,
  PhoneListSkeleton,
  PhoneListMessage,
} from "@/components/phone/PhoneList";
import { PHONE_FILTER_ROW } from "@/components/phone/phoneStyles";
import { cn, parsePageParam } from "@/util/utils";
import {
  basicLocalTimeFormat,
  basicTimeFormat,
  compactLocalDateTime,
} from "@/util/timeFormat";
import type { OrganizationScheduleItem } from "@/routes/workflows/types/scheduleTypes";
import { DispatchStatusPill } from "@/routes/workflows/editor/panels/schedulePanel/DispatchStatusPill";
import { CreateOrgScheduleDialog } from "./CreateOrgScheduleDialog";

type ScheduleStatus = "active" | "paused";

const STATUS_OPTIONS: Array<{ label: string; value: ScheduleStatus }> = [
  { label: "Active", value: "active" },
  { label: "Paused", value: "paused" },
];

function StatusDisplay({ enabled }: Readonly<{ enabled: boolean }>) {
  return (
    <Pill tone={enabled ? "success" : "queued"} className="capitalize">
      {enabled ? "active" : "paused"}
    </Pill>
  );
}

function RunTimeDisplay({ time }: Readonly<{ time: string | null }>) {
  if (!time) {
    return null;
  }
  return (
    <span title={basicTimeFormat(time)}>{basicLocalTimeFormat(time)}</span>
  );
}

const PAGE_SIZE_OPTIONS = ["10", "25", "50"];

function SchedulesPage() {
  const isPhone = useIsBelowMd();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const page = parsePageParam(searchParams.get("page"));
  const pageSize = Number(searchParams.get("page_size") || "10");
  const [search, setSearch] = useState("");
  const [debouncedSearch] = useDebounce(search, 500);
  const [statusFilters, setStatusFilters] = useState<ScheduleStatus[]>([]);
  const [isBulkOperating, setIsBulkOperating] = useState(false);
  const [deleteDialog, setDeleteDialog] = useState<{
    open: boolean;
    schedule: OrganizationScheduleItem | null;
  }>({ open: false, schedule: null });
  const [bulkDeleteDialog, setBulkDeleteDialog] = useState<{
    open: boolean;
    count: number;
  }>({ open: false, count: 0 });
  const [createDialogOpen, setCreateDialogOpen] = useState(false);

  const credentialGetter = useCredentialGetter();
  const queryClient = useQueryClient();

  const statusFilter =
    statusFilters.length === 1 ? statusFilters[0] : undefined;

  const { data, isLoading, isError, error } = useOrganizationSchedulesQuery({
    page,
    pageSize,
    statusFilter,
    search: debouncedSearch || undefined,
  });
  const errorDetail = getErrorDetail(error);

  const enableMutation = useEnableScheduleMutation();
  const disableMutation = useDisableScheduleMutation();
  const deleteMutation = useDeleteOrgScheduleMutation();
  const duplicateMutation = useDuplicateScheduleMutation();

  const schedules = useMemo(() => data?.schedules ?? [], [data]);
  const totalCount = data?.total_count ?? 0;
  const totalPages = Math.max(1, Math.ceil(totalCount / pageSize));

  // cronBelowMinInterval samples up to 2000 future fires; memoize per cron string
  // so unrelated re-renders (selection, dialogs) don't re-run it for every row.
  const cronsBelowMinInterval = useMemo(() => {
    const violations = new Set<string>();
    for (const schedule of schedules) {
      if (
        schedule.cron_expression &&
        cronBelowMinInterval(schedule.cron_expression)
      ) {
        violations.add(schedule.cron_expression);
      }
    }
    return violations;
  }, [schedules]);

  const {
    selected,
    selectedItems: selectedSchedules,
    isSelected,
    allSelected,
    someSelected,
    handleSelect,
    toggleSelectAll,
    clearSelection,
    replaceSelection,
  } = useRowSelection({
    items: schedules,
    getId: (s) => s.workflow_schedule_id,
    resetKey: JSON.stringify([page, pageSize, statusFilters, debouncedSearch]),
  });

  function setPage(p: number) {
    const params = new URLSearchParams(searchParams);
    params.set("page", String(p));
    setSearchParams(params);
  }

  function setPageSize(size: string) {
    const params = new URLSearchParams(searchParams);
    params.set("page_size", size);
    params.set("page", "1");
    setSearchParams(params);
  }

  function handleDeleteConfirm() {
    if (!deleteDialog.schedule) return;
    deleteMutation.mutate(deleteDialog.schedule, {
      onSettled: () => {
        setDeleteDialog({ open: false, schedule: null });
      },
    });
  }

  async function runBulkOperation(
    items: OrganizationScheduleItem[],
    makeTask: (
      client: Awaited<ReturnType<typeof getClient>>,
      item: OrganizationScheduleItem,
    ) => Promise<void>,
    successLabel: string,
    failureLabel: string,
  ) {
    if (items.length === 0) return;
    setIsBulkOperating(true);
    try {
      const client = await getClient(credentialGetter);
      const results = await runWithConcurrency(
        items.map((item) => () => makeTask(client, item)),
        BULK_CONCURRENCY_LIMIT,
      );
      const succeeded = results.filter((r) => r.status === "fulfilled").length;
      bulkResultToast({
        succeeded,
        total: items.length,
        results,
        successTitle: (n) =>
          `${n} schedule${n !== 1 ? "s" : ""} ${successLabel} successfully.`,
        failureTitle: (n) =>
          `Failed to ${failureLabel} ${n} schedule${n !== 1 ? "s" : ""}.`,
        partialTitle: (successCount, failedCount) =>
          `${successCount} schedule${successCount !== 1 ? "s" : ""} ${successLabel} successfully. ${failedCount} failed.`,
      });
      if (succeeded === items.length) {
        clearSelection();
      } else if (succeeded > 0) {
        // Keep only failed items selected so the user can retry
        const failedIds = new Set<string>();
        results.forEach((result, i) => {
          if (result.status === "rejected") {
            failedIds.add(items[i]!.workflow_schedule_id);
          }
        });
        replaceSelection(failedIds);
      }
      queryClient.invalidateQueries({ queryKey: ["organizationSchedules"] });
      queryClient.invalidateQueries({ queryKey: ["scheduleDetail"] });
    } finally {
      setIsBulkOperating(false);
    }
  }

  const selectedRecurring = selectedSchedules.filter((s) => s.run_at == null);

  function recurringOnly(action: string) {
    const skipped = selectedSchedules.length - selectedRecurring.length;
    if (skipped > 0) {
      toast({
        title: `Skipped ${skipped} one-time schedule${skipped !== 1 ? "s" : ""}.`,
        description: `One-time schedules cannot be ${action}.`,
      });
    }
    return selectedRecurring;
  }

  function handleBulkActivate() {
    const toActivate = recurringOnly("activated").filter((s) => !s.enabled);
    if (toActivate.length === 0) {
      toast({ title: "All selected schedules are already active." });
      return;
    }
    void runBulkOperation(
      toActivate,
      (client, item) =>
        client.post(
          `/workflows/${item.workflow_permanent_id}/schedules/${item.workflow_schedule_id}/enable`,
        ),
      "activated",
      "activate",
    );
  }

  function handleBulkPause() {
    const toPause = recurringOnly("paused").filter((s) => s.enabled);
    if (toPause.length === 0) {
      toast({ title: "All selected schedules are already paused." });
      return;
    }
    void runBulkOperation(
      toPause,
      (client, item) =>
        client.post(
          `/workflows/${item.workflow_permanent_id}/schedules/${item.workflow_schedule_id}/disable`,
        ),
      "paused",
      "pause",
    );
  }

  function handleBulkDuplicate() {
    void runBulkOperation(
      recurringOnly("duplicated"),
      (client, item) =>
        client.post(
          `/workflows/${item.workflow_permanent_id}/schedules`,
          buildDuplicateSchedulePayload(item),
        ),
      "duplicated",
      "duplicate",
    );
  }

  function handleBulkDelete() {
    setBulkDeleteDialog({ open: true, count: selected.size });
  }

  async function handleBulkDeleteConfirm() {
    await runBulkOperation(
      selectedSchedules,
      (client, item) =>
        client.delete(
          `/workflows/${item.workflow_permanent_id}/schedules/${item.workflow_schedule_id}`,
        ),
      "deleted",
      "delete",
    );

    setBulkDeleteDialog({ open: false, count: 0 });
  }

  const showCheckbox = schedules.length > 0;
  const columnCount = showCheckbox ? 7 : 6;

  const createButton = (
    <Button className="max-md:h-11" onClick={() => setCreateDialogOpen(true)}>
      <PlusIcon className="mr-1.5 size-4" />
      Create Schedule
    </Button>
  );
  function renderMenu(
    schedule: OrganizationScheduleItem,
    onSelect?: () => void,
  ) {
    return (
      <DropdownMenu modal={false}>
        <DropdownMenuTrigger asChild>
          <Button
            aria-label={`Actions for ${schedule.name || schedule.workflow_title}`}
            variant="ghost"
            size="icon"
            className="text-muted-foreground hover:text-foreground"
          >
            <DotsHorizontalIcon className="size-4" />
          </Button>
        </DropdownMenuTrigger>
        <DropdownMenuContent align="end">
          {schedule.run_at != null ? null : schedule.enabled ? (
            <DropdownMenuItem onSelect={() => disableMutation.mutate(schedule)}>
              <PauseIcon className="mr-2 size-4" />
              Pause
            </DropdownMenuItem>
          ) : (
            <DropdownMenuItem onSelect={() => enableMutation.mutate(schedule)}>
              <PlayIcon className="mr-2 size-4" />
              Activate
            </DropdownMenuItem>
          )}
          {schedule.run_at == null && (
            <DropdownMenuItem
              onSelect={() => duplicateMutation.mutate(schedule)}
            >
              <CopyIcon className="mr-2 size-4" />
              Duplicate
            </DropdownMenuItem>
          )}
          {onSelect && (
            <DropdownMenuItem onSelect={onSelect}>
              <CheckCircledIcon className="mr-2 size-4" />
              Select
            </DropdownMenuItem>
          )}
          <DropdownMenuItem
            onSelect={() => setDeleteDialog({ open: true, schedule })}
            className="text-destructive-text focus:text-destructive-text"
          >
            <TrashIcon className="mr-2 size-4" />
            Delete
          </DropdownMenuItem>
        </DropdownMenuContent>
      </DropdownMenu>
    );
  }

  function openSchedule(schedule: OrganizationScheduleItem) {
    navigate(
      `/schedules/${schedule.workflow_permanent_id}/${schedule.workflow_schedule_id}`,
      { state: { workflowTitle: schedule.workflow_title } },
    );
  }

  function renderPhoneList() {
    if (isLoading) return <PhoneListSkeleton />;
    if (isError)
      return (
        <PhoneListMessage>
          Failed to load schedules.
          <div className="[overflow-wrap:anywhere]">{errorDetail}</div>
        </PhoneListMessage>
      );
    if (!schedules.length)
      return <PhoneListMessage>No schedules found.</PhoneListMessage>;
    return (
      <PhoneList>
        {schedules.map((schedule, index) => {
          const onToggle = () => handleSelect(index, false);
          const nextRun =
            schedule.dispatch_status === "pending"
              ? schedule.run_at
              : schedule.next_run;
          const invalidCron =
            schedule.cron_expression &&
            cronsBelowMinInterval.has(schedule.cron_expression);
          return (
            <PhoneCard
              key={schedule.workflow_schedule_id}
              title={schedule.workflow_title || "Untitled agent"}
              onOpen={() => openSchedule(schedule)}
              leading={
                <PhoneCardIcon>
                  <CalendarIcon className="size-[18px]" />
                </PhoneCardIcon>
              }
              selection={{
                active: selectedSchedules.length > 0,
                selected: isSelected(schedule.workflow_schedule_id),
                onToggle,
                label: `Select schedule ${schedule.name ?? schedule.workflow_title}`,
              }}
              trailing={renderMenu(schedule, onToggle)}
            >
              <div className="[overflow-wrap:anywhere]">
                {schedule.name && <>{schedule.name} · </>}
                {describeCadence(schedule)}
              </div>
              <div className="flex flex-wrap items-center gap-2 [&>div]:px-2 [&>div]:py-0.5 [&>div]:text-[13px]">
                {schedule.run_at != null ? (
                  schedule.dispatch_status && (
                    <DispatchStatusPill status={schedule.dispatch_status} />
                  )
                ) : (
                  <StatusDisplay enabled={schedule.enabled} />
                )}
                {nextRun && (
                  <span>Next run {compactLocalDateTime(nextRun)}</span>
                )}
              </div>
              {invalidCron && (
                <span className="text-amber-400">
                  Runs more often than the 5-minute minimum.
                </span>
              )}
            </PhoneCard>
          );
        })}
      </PhoneList>
    );
  }

  return (
    <div className="space-y-6 max-md:space-y-4">
      {/* Header */}
      <div className="flex items-center justify-between">
        <h1 className="text-2xl max-md:font-semibold">Schedules</h1>
        {isPhone && createButton}
      </div>

      {/* Search + Filters + Create */}
      <div className="flex flex-wrap items-center justify-between gap-y-2">
        <div className="flex flex-wrap items-center gap-3 max-md:w-full max-md:gap-2">
          <TableSearchInput
            value={search}
            onChange={(value) => {
              setSearch(value);
              if (isPhone && page !== 1) setPage(1);
            }}
            placeholder={
              isPhone
                ? "Search agents or schedules…"
                : "Search by agent or schedule name..."
            }
            className="w-64 max-md:w-full"
          />
          {isPhone ? (
            <div
              className={cn("flex gap-2", PHONE_FILTER_ROW)}
              role="group"
              aria-label="Filter by status"
            >
              {[{ label: "All", value: undefined }, ...STATUS_OPTIONS].map(
                ({ label, value }) => (
                  <Button
                    key={label}
                    variant={statusFilter === value ? "secondary" : "outline"}
                    aria-pressed={statusFilter === value}
                    onClick={() => {
                      setStatusFilters(value ? [value] : []);
                      setPage(1);
                    }}
                  >
                    {label}
                  </Button>
                ),
              )}
            </div>
          ) : (
            <DropdownMenu modal={false}>
              <DropdownMenuTrigger asChild>
                <Button variant="outline">
                  Filter by Status
                  <ChevronDownIcon className="ml-2 size-4" />
                </Button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="start">
                {STATUS_OPTIONS.map((opt) => (
                  <div
                    key={opt.value}
                    className="flex items-center gap-2 p-2 text-sm"
                  >
                    <Checkbox
                      id={`schedule-status-${opt.value}`}
                      checked={statusFilters.includes(opt.value)}
                      onCheckedChange={(checked) => {
                        setStatusFilters((prev) =>
                          checked
                            ? [...prev, opt.value]
                            : prev.filter((f) => f !== opt.value),
                        );
                        setPage(1);
                      }}
                    />
                    <label htmlFor={`schedule-status-${opt.value}`}>
                      {opt.label}
                    </label>
                  </div>
                ))}
                {statusFilters.length > 0 && (
                  <button
                    type="button"
                    className="w-full cursor-pointer p-2 text-left text-sm text-slate-400 hover:text-slate-200"
                    onClick={() => {
                      setStatusFilters([]);
                      setPage(1);
                    }}
                  >
                    Clear all
                  </button>
                )}
              </DropdownMenuContent>
            </DropdownMenu>
          )}
        </div>
        {!isPhone && createButton}
      </div>

      {isPhone ? (
        <>
          {renderPhoneList()}
          {(totalPages > 1 || page > 1) && !isLoading && !isError && (
            <Pagination>
              <PaginationContent>
                <PaginationItem>
                  <PaginationPrevious
                    className="h-11 px-2"
                    isDisabled={page <= 1}
                    onClick={() => setPage(page - 1)}
                  />
                </PaginationItem>
                <PaginationItem>
                  <span
                    className="text-sm text-muted-foreground"
                    aria-current="page"
                  >
                    Page {page} of {totalPages}
                  </span>
                </PaginationItem>
                <PaginationItem>
                  <PaginationNext
                    className="h-11 px-2"
                    isDisabled={page >= totalPages}
                    onClick={() => setPage(page + 1)}
                  />
                </PaginationItem>
              </PaginationContent>
            </Pagination>
          )}
        </>
      ) : (
        <div className="space-y-4">
          <div>
            <Table className="min-w-[960px] table-fixed">
              <TableHeader>
                <TableRow className="group/header">
                  {showCheckbox && (
                    <SelectionHeaderCheckboxCell
                      className="w-[3%]"
                      allSelected={allSelected}
                      someSelected={someSelected}
                      hasSelection={selected.size > 0}
                      onToggleAll={toggleSelectAll}
                      ariaLabel="Select all schedules"
                    />
                  )}
                  <TableHead className={showCheckbox ? "w-[28%]" : "w-[31%]"}>
                    Agent
                  </TableHead>
                  <TableHead className="w-[20%]">Name</TableHead>
                  <TableHead className="w-[20%]">Schedule</TableHead>
                  <TableHead className="w-[17%]">Next run</TableHead>
                  <TableHead className="w-[7%]">Status</TableHead>
                  <TableHead className="w-[5%]" />
                </TableRow>
              </TableHeader>
              <TableBody>
                {isLoading && (
                  <TableRow>
                    <TableCell
                      colSpan={columnCount}
                      className="py-8 text-center"
                    >
                      <ReloadIcon className="mx-auto size-5 animate-spin text-slate-400" />
                    </TableCell>
                  </TableRow>
                )}
                {isError && (
                  <TableRow>
                    <TableCell
                      colSpan={columnCount}
                      className="py-8 text-center text-sm text-red-400"
                    >
                      Failed to load schedules.
                      {errorDetail && (
                        <span className="block text-xs text-slate-500">
                          {errorDetail}
                        </span>
                      )}
                    </TableCell>
                  </TableRow>
                )}
                {!isLoading && !isError && schedules.length === 0 && (
                  <TableRow>
                    <TableCell
                      colSpan={columnCount}
                      className="py-8 text-center text-sm text-slate-500"
                    >
                      No schedules found.
                    </TableCell>
                  </TableRow>
                )}
                {schedules.map((schedule, index) => (
                  <TableRow
                    key={schedule.workflow_schedule_id}
                    tabIndex={0}
                    aria-label={`Open schedule ${schedule.name ?? schedule.workflow_title}`}
                    data-state={
                      isSelected(schedule.workflow_schedule_id)
                        ? "selected"
                        : undefined
                    }
                    className="group/row cursor-pointer select-none hover:bg-muted/50 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-[-2px] focus-visible:outline-primary"
                    onClick={() => openSchedule(schedule)}
                    onKeyDown={(e) => {
                      if (e.target !== e.currentTarget) return;
                      if (e.key === "Enter" || e.key === " ") {
                        e.preventDefault();
                        openSchedule(schedule);
                      }
                    }}
                  >
                    {showCheckbox && (
                      <SelectionCheckboxCell
                        index={index}
                        checked={isSelected(schedule.workflow_schedule_id)}
                        hasSelection={selected.size > 0}
                        onSelect={handleSelect}
                        ariaLabel={`Select schedule ${schedule.name ?? schedule.workflow_title}`}
                      />
                    )}
                    <TableCell className="truncate font-medium">
                      {schedule.workflow_title}
                    </TableCell>
                    <TableCell className="truncate text-slate-400">
                      {schedule.name}
                    </TableCell>
                    <TableCell className="text-slate-400">
                      <div className="flex items-center gap-1.5">
                        <span className="truncate">
                          {describeCadence(schedule)}
                        </span>
                        {schedule.cron_expression &&
                          cronsBelowMinInterval.has(
                            schedule.cron_expression,
                          ) && (
                            <Tip content="This schedule fires more often than the 5-minute minimum. Saving any change requires updating its cron expression first.">
                              <ExclamationTriangleIcon className="size-3.5 shrink-0 text-amber-400" />
                            </Tip>
                          )}
                      </div>
                    </TableCell>
                    <TableCell className="text-slate-400">
                      <RunTimeDisplay
                        time={
                          schedule.dispatch_status === "pending"
                            ? schedule.run_at
                            : schedule.next_run
                        }
                      />
                    </TableCell>
                    <TableCell>
                      {schedule.run_at != null ? (
                        schedule.dispatch_status && (
                          <DispatchStatusPill
                            status={schedule.dispatch_status}
                          />
                        )
                      ) : (
                        <StatusDisplay enabled={schedule.enabled} />
                      )}
                    </TableCell>
                    <TableCell onClick={(e) => e.stopPropagation()}>
                      {/* Row menus yield to the bulk bar while any selection is active. */}
                      {selected.size === 0 && renderMenu(schedule)}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
            {/* Pagination with Items per page */}
            <div className="grid grid-cols-3 items-center px-4 py-2">
              <div className="flex items-center gap-2">
                <span className="whitespace-nowrap text-sm text-slate-400">
                  Items per page
                </span>
                <Select value={String(pageSize)} onValueChange={setPageSize}>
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
              <div className="justify-self-center">
                {totalPages > 1 && (
                  <Pagination>
                    <PaginationContent>
                      <PaginationItem>
                        <PaginationPrevious
                          onClick={() => setPage(Math.max(1, page - 1))}
                          className={
                            page <= 1
                              ? "pointer-events-none opacity-50"
                              : "cursor-pointer"
                          }
                        />
                      </PaginationItem>
                      {Array.from({ length: totalPages }, (_, i) => i + 1).map(
                        (p) => (
                          <PaginationItem key={p}>
                            <PaginationLink
                              onClick={() => setPage(p)}
                              isActive={p === page}
                              className="cursor-pointer"
                            >
                              {p}
                            </PaginationLink>
                          </PaginationItem>
                        ),
                      )}
                      <PaginationItem>
                        <PaginationNext
                          onClick={() =>
                            setPage(Math.min(totalPages, page + 1))
                          }
                          className={
                            page >= totalPages
                              ? "pointer-events-none opacity-50"
                              : "cursor-pointer"
                          }
                        />
                      </PaginationItem>
                    </PaginationContent>
                  </Pagination>
                )}
              </div>
            </div>
          </div>
        </div>
      )}

      {/* Multi-select bulk action bar */}
      {selectedSchedules.length > 0 && (
        <SelectionBar
          count={selectedSchedules.length}
          onSelectAll={allSelected ? undefined : toggleSelectAll}
          isOperating={isBulkOperating}
          onClear={clearSelection}
        >
          <Button
            size="sm"
            variant="ghost"
            onClick={handleBulkActivate}
            disabled={isBulkOperating || selectedRecurring.length === 0}
          >
            <PlayIcon className="mr-1.5 size-3.5 max-md:mr-0 max-md:size-[18px]" />
            <span className="max-md:sr-only">Activate</span>
          </Button>
          <Button
            size="sm"
            variant="ghost"
            onClick={handleBulkPause}
            disabled={isBulkOperating || selectedRecurring.length === 0}
          >
            <PauseIcon className="mr-1.5 size-3.5 max-md:mr-0 max-md:size-[18px]" />
            <span className="max-md:sr-only">Pause</span>
          </Button>
          {isPhone ? (
            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <Button
                  size="icon"
                  variant="ghost"
                  disabled={isBulkOperating}
                  aria-label="More actions"
                >
                  <DotsHorizontalIcon className="size-5" />
                </Button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="end">
                <DropdownMenuItem
                  onSelect={handleBulkDuplicate}
                  disabled={selectedRecurring.length === 0}
                >
                  <CopyIcon className="mr-2 size-4" />
                  Duplicate
                </DropdownMenuItem>
                <DropdownMenuItem
                  className="text-destructive-text focus:text-destructive-text"
                  onSelect={handleBulkDelete}
                >
                  <TrashIcon className="mr-2 size-4" />
                  Delete
                </DropdownMenuItem>
              </DropdownMenuContent>
            </DropdownMenu>
          ) : (
            <>
              <Button
                size="sm"
                variant="ghost"
                onClick={handleBulkDuplicate}
                disabled={isBulkOperating || selectedRecurring.length === 0}
              >
                <CopyIcon className="mr-1.5 size-3.5" />
                Duplicate
              </Button>
              <Button
                size="sm"
                variant="ghost"
                className="text-destructive hover:bg-destructive/10 hover:text-destructive"
                onClick={handleBulkDelete}
                disabled={isBulkOperating}
              >
                <TrashIcon className="mr-1.5 size-3.5" />
                Delete
              </Button>
            </>
          )}
        </SelectionBar>
      )}

      {/* Bulk delete confirmation dialog */}
      <ConfirmDialog
        open={bulkDeleteDialog.open}
        onOpenChange={(open) => {
          if (!open) {
            setBulkDeleteDialog({ open: false, count: 0 });
          }
        }}
        title={`Delete ${bulkDeleteDialog.count} schedule${
          bulkDeleteDialog.count === 1 ? "" : "s"
        }?`}
        description={
          <p>
            {bulkDeleteDialog.count}{" "}
            {bulkDeleteDialog.count === 1 ? "schedule" : "schedules"} will be
            permanently deleted.
          </p>
        }
        itemCount={bulkDeleteDialog.count}
        isPending={isBulkOperating}
        onConfirm={() => {
          void handleBulkDeleteConfirm();
        }}
      />

      {/* Delete confirmation dialog */}
      <ConfirmDialog
        open={deleteDialog.open}
        onOpenChange={(open) => {
          if (!open) {
            setDeleteDialog({ open: false, schedule: null });
          }
        }}
        title="Delete schedule?"
        description={<p>This schedule will be permanently deleted.</p>}
        isPending={deleteMutation.isPending}
        onConfirm={handleDeleteConfirm}
      />

      {/* Create Schedule Dialog */}
      <CreateOrgScheduleDialog
        open={createDialogOpen}
        onOpenChange={setCreateDialogOpen}
      />
    </div>
  );
}

export { SchedulesPage };
