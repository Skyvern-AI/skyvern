import {
  GlobeIcon,
  OpenInNewWindowIcon,
  PlusIcon,
  ReloadIcon,
} from "@radix-ui/react-icons";
import { useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";

import {
  BROWSER_SESSION_MAX_TIMEOUT_MINUTES,
  BROWSER_SESSION_MIN_TIMEOUT_MINUTES,
  ProxyLocation,
} from "@/api/types";

import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import {
  Drawer,
  DrawerContent,
  DrawerDescription,
  DrawerHeader,
  DrawerTitle,
} from "@/components/ui/drawer";
import { CreatorDirectoryBoundary } from "@/components/CreatorDirectoryBoundary";
import { WorkflowCreatorLabel } from "@/routes/workflows/components/WorkflowCreatorLabel";
import { useCreatorColumnEnabled } from "@/store/WorkflowCreatorContext";
import { HelpTooltip } from "@/components/HelpTooltip";
import { Pill } from "@/components/StatusBadge";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { SimplePagination } from "@/components/ui/pagination";
import { ProxySelector } from "@/components/ProxySelector";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableMessageRow,
  TableRow,
} from "@/components/ui/table";
import { useBrowserSessionsQuery } from "@/routes/browserSessions/hooks/useBrowserSessionsQuery";
import { useCreateBrowserSessionMutation } from "@/routes/browserSessions/hooks/useCreateBrowserSessionMutation";
import {
  type BrowserSession,
  type BrowserSessionExtension,
  type BrowserSessionType,
} from "@/routes/workflows/types/browserSessionTypes";
import { CopyButton } from "@/components/CopyButton";
import { useIsBelowMd } from "@/hooks/useIsBelowMd";
import { Dialog, DialogContent, DialogTitle } from "@/components/ui/dialog";
import {
  PhoneCard,
  PhoneCardIcon,
  PhoneCardMeta,
  PhoneList,
  PhoneListMessage,
  PhoneListSkeleton,
} from "@/components/phone/PhoneList";
import { phoneStatusLabel } from "@/components/phone/phoneStyles";
import { RowActionsKebab, type RowActionItem } from "@/components/RowActions";
import { useHasCapability } from "@/store/PageSlots";
import { BrowserEmbedDialog } from "./BrowserEmbedDialog";
import { BrowserEmbedRows } from "./BrowserEmbedRows";
import type { BrowserEmbed } from "./browserEmbeds";
import { copyRowAction } from "./copyRowAction";
import {
  basicTimeFormat,
  compactLocalDateTime,
  formatExecutionTime,
} from "@/util/timeFormat";
import { cn, formatMs, parsePageParam, toDate } from "@/util/utils";

function sessionIsOpen(browserSession: BrowserSession): boolean {
  return (
    browserSession.completed_at === null && browserSession.started_at !== null
  );
}

const No = () => <Pill tone="neutral">No</Pill>;

const Yes = () => <Pill tone="success">Yes</Pill>;

const BROWSER_TYPE_OPTIONS: Array<{
  value: BrowserSessionType;
  shortLabel: string;
  label: string;
}> = [
  { value: "msedge", label: "Microsoft Edge", shortLabel: "Edge" },
  { value: "chrome", label: "Google Chrome", shortLabel: "Chrome" },
  {
    value: "stealth-chromium",
    label: "Stealth Chromium",
    shortLabel: "Stealth Chromium",
  },
];

const EXTENSION_OPTIONS: Array<{
  value: BrowserSessionExtension;
  label: string;
  description: string;
  enterprise?: boolean;
}> = [
  {
    value: "ad-blocker",
    label: "Ad Blocker",
    description: "Blocks ads and common trackers in session pages.",
  },
  {
    value: "captcha-solver",
    label: "Captcha Solver",
    description: "Enables automated captcha solving when available.",
    enterprise: true,
  },
];

function BrowserSessionCard({ session }: { session: BrowserSession }) {
  const navigate = useNavigate();
  const path = `/browser-session/${session.browser_session_id}`;
  const open = sessionIsOpen(session);
  const title = session.started_at
    ? compactLocalDateTime(session.started_at)
    : "Browser session";
  const browser = BROWSER_TYPE_OPTIONS.find(
    (option) => option.value === session.browser_type,
  )?.shortLabel;
  const duration =
    session.started_at &&
    formatExecutionTime(session.started_at, session.completed_at);
  const actions: RowActionItem[] = [
    {
      kind: "item",
      label: "Open session",
      icon: <OpenInNewWindowIcon className="mr-2 size-4" />,
      onSelect: () => navigate(path),
    },
    copyRowAction("Copy session ID", session.browser_session_id),
  ];
  if (session.browser_address) {
    actions.push(copyRowAction("Copy CDP URL", session.browser_address));
  }
  return (
    <PhoneCard
      to={path}
      title={title}
      leading={
        <PhoneCardIcon
          className={open ? "bg-badge-success text-foreground" : undefined}
        >
          <GlobeIcon className="size-[18px]" />
        </PhoneCardIcon>
      }
      trailing={
        <RowActionsKebab
          items={actions}
          ariaLabel={`Actions for session ${title}`}
        />
      }
    >
      <PhoneCardMeta>
        <span className="font-medium text-foreground/80">
          {open
            ? session.runnable_id
              ? "Occupied"
              : "Open"
            : phoneStatusLabel(session.status)}
        </span>
        {browser && <span>{browser}</span>}
        {duration ? (
          <span>{duration}</span>
        ) : session.timeout ? (
          <span>{session.timeout}m timeout</span>
        ) : null}
      </PhoneCardMeta>
    </PhoneCard>
  );
}

function BrowserSessionsContent() {
  const isPhone = useIsBelowMd();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const [isDrawerOpen, setIsDrawerOpen] = useState(false);
  const canEmbed = useHasCapability("api_key.create");
  const [embedForm, setEmbedForm] = useState<"new" | BrowserEmbed | null>(null);
  const [turnOffTarget, setTurnOffTarget] = useState<BrowserEmbed | null>(null);
  const showCreator = useCreatorColumnEnabled();
  const columnCount = showCreator ? 7 : 6;
  const [sessionOptions, setSessionOptions] = useState<{
    proxyLocation: ProxyLocation;
    timeoutMinutes: number | null;
    browserType: BrowserSessionType | null;
    extensions: BrowserSessionExtension[];
  }>({
    proxyLocation: ProxyLocation.Residential,
    timeoutMinutes: 60,
    browserType: null,
    extensions: [],
  });

  const page = parsePageParam(searchParams.get("page"));
  const itemsPerPage = searchParams.get("page_size")
    ? Number(searchParams.get("page_size"))
    : 10;

  function setParamPatch(patch: Record<string, string>) {
    const params = new URLSearchParams(searchParams);
    Object.entries(patch).forEach(([k, v]) => params.set(k, v));
    setSearchParams(params, { replace: true });
  }

  const createBrowserSessionMutation = useCreateBrowserSessionMutation();

  const {
    data: browserSessions = [],
    isLoading,
    isError,
    refetch,
  } = useBrowserSessionsQuery(page, itemsPerPage);

  const { data: nextPageBrowserSessions } = useBrowserSessionsQuery(
    page + 1,
    itemsPerPage,
  );

  const isNextDisabled =
    isLoading ||
    !nextPageBrowserSessions ||
    nextPageBrowserSessions.length === 0;

  function handleRowClick(
    e: React.MouseEvent<HTMLTableRowElement>,
    browserSessionId: string,
  ) {
    if (e.ctrlKey || e.metaKey) {
      window.open(
        window.location.origin + `/browser-session/${browserSessionId}`,
        "_blank",
        "noopener,noreferrer",
      );
    } else {
      navigate(`/browser-session/${browserSessionId}`);
    }
  }

  function toggleExtension(extension: BrowserSessionExtension) {
    setSessionOptions((prev) => {
      const exists = prev.extensions.includes(extension);
      return {
        ...prev,
        extensions: exists
          ? prev.extensions.filter((item) => item !== extension)
          : [...prev.extensions, extension],
      };
    });
  }

  const embedButton = canEmbed && (
    <Button
      variant="secondary"
      className="max-md:h-11 max-md:px-3"
      onClick={() => setEmbedForm("new")}
    >
      Embed
    </Button>
  );
  const embedRows = canEmbed && (
    <BrowserEmbedRows onEdit={setEmbedForm} onTurnOff={setTurnOffTarget} />
  );
  const createButton = (
    <Button
      className="max-md:h-11"
      disabled={createBrowserSessionMutation.isPending}
      onClick={() => {
        setIsDrawerOpen(true);
      }}
    >
      {createBrowserSessionMutation.isPending ? (
        <ReloadIcon className="mr-2 h-4 w-4 animate-spin" />
      ) : (
        <PlusIcon className="mr-2 h-4 w-4" />
      )}
      Create
    </Button>
  );
  const sessionForm = (
    <div className="mt-8 flex flex-col gap-4 max-md:mt-0 max-md:text-sm max-md:[&_button[role=combobox]]:h-11">
      <div className="space-y-2">
        <div className="flex gap-2">
          <Label>Proxy Location</Label>
          <HelpTooltip
            className="max-md:hidden"
            content="Route Skyvern through one of our available proxies."
          />
        </div>
        <ProxySelector
          value={sessionOptions.proxyLocation}
          allowGranularSearch={false}
          className="max-md:h-11"
          popoverClassName="max-md:max-w-[calc(100vw-2rem)] max-md:[&_[cmdk-item]]:min-h-10"
          modalPopover
          onChange={(value) => {
            setSessionOptions((prev) => ({
              ...prev,
              proxyLocation: value,
            }));
          }}
        />
      </div>
      <div className="space-y-2">
        <div className="flex items-center gap-2">
          <Label>Timeout (Minutes)</Label>
          <HelpTooltip
            className="max-md:hidden"
            content="Duration to keep the browser session open. Automatically extends as it is used."
          />
        </div>
        <Input
          type="number"
          className="max-md:h-11"
          min={BROWSER_SESSION_MIN_TIMEOUT_MINUTES}
          max={BROWSER_SESSION_MAX_TIMEOUT_MINUTES}
          value={sessionOptions.timeoutMinutes ?? ""}
          aria-label="Timeout (Minutes)"
          placeholder="timeout (minutes)"
          onChange={(event) => {
            const value =
              event.target.value === ""
                ? null
                : parseInt(event.target.value, 10);
            setSessionOptions({
              ...sessionOptions,
              timeoutMinutes: value,
            });
          }}
        />
        {isPhone && (
          <p className="text-[13px] text-muted-foreground">
            The timeout extends while you use the browser.
          </p>
        )}
      </div>
      <div className="space-y-2">
        <div className="flex items-center gap-2">
          <Label>Browser Type</Label>
          <HelpTooltip
            className="max-md:hidden"
            content="Choose the browser engine for this session. Leave default to use server defaults."
          />
        </div>
        <Select
          value={sessionOptions.browserType ?? "default"}
          onValueChange={(value) => {
            setSessionOptions((prev) => ({
              ...prev,
              browserType:
                value === "default" ? null : (value as BrowserSessionType),
            }));
          }}
        >
          <SelectTrigger aria-label="Browser Type">
            <SelectValue />
          </SelectTrigger>
          <SelectContent className="max-md:[&_[role=option]]:min-h-11">
            <SelectItem value="default">Default</SelectItem>
            {BROWSER_TYPE_OPTIONS.map((browserType) => (
              <SelectItem key={browserType.value} value={browserType.value}>
                {browserType.label}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>
      <div className="space-y-2">
        <div className="flex items-center gap-2">
          <Label>Extensions</Label>
          <HelpTooltip
            className="max-md:hidden"
            content="Optional browser extensions to install when the session starts."
          />
        </div>
        <div className="space-y-2 rounded-md border p-3 max-md:pt-1">
          {EXTENSION_OPTIONS.map((extension) => (
            <div
              key={extension.value}
              className="flex items-start space-x-2 max-md:items-center max-md:space-x-3"
            >
              <Checkbox
                className="max-md:relative max-md:after:absolute max-md:after:-inset-3"
                id={`extension-${extension.value}`}
                checked={sessionOptions.extensions.includes(extension.value)}
                onCheckedChange={() => {
                  toggleExtension(extension.value);
                }}
              />
              <div className="grid gap-1 max-md:gap-0">
                <Label
                  htmlFor={`extension-${extension.value}`}
                  className="font-medium max-md:flex max-md:min-h-10 max-md:items-center"
                >
                  <span className="inline-flex items-center gap-2 max-md:flex-wrap">
                    <span>{extension.label}</span>
                    {extension.enterprise ? (
                      <span className="rounded bg-amber-500/20 px-1.5 py-0.5 text-[10px] font-medium text-amber-400 max-md:text-[13px]">
                        Enterprise
                      </span>
                    ) : null}
                  </span>
                </Label>
                <p className="text-xs text-muted-foreground max-md:text-[13px]">
                  {extension.description}
                </p>
              </div>
            </div>
          ))}
        </div>
      </div>
      <Button
        disabled={
          createBrowserSessionMutation.isPending ||
          sessionOptions.timeoutMinutes === null ||
          Number.isNaN(sessionOptions.timeoutMinutes) ||
          sessionOptions.timeoutMinutes < BROWSER_SESSION_MIN_TIMEOUT_MINUTES ||
          sessionOptions.timeoutMinutes > BROWSER_SESSION_MAX_TIMEOUT_MINUTES
        }
        className="mt-6 w-full max-md:mt-0 max-md:h-11"
        onClick={() => {
          createBrowserSessionMutation.mutate({
            proxyLocation: sessionOptions.proxyLocation,
            timeout: sessionOptions.timeoutMinutes,
            browserType: sessionOptions.browserType,
            extensions: sessionOptions.extensions,
          });
        }}
      >
        {createBrowserSessionMutation.isPending ? (
          <ReloadIcon className="mr-2 h-4 w-4 animate-spin" />
        ) : (
          <PlusIcon className="mr-2 h-4 w-4" />
        )}
        Create
      </Button>
    </div>
  );

  return (
    <div className="container mx-auto space-y-6 max-md:space-y-4">
      {isPhone ? (
        <>
          <header className="space-y-2">
            <div className="flex items-center justify-between">
              <h1 className="text-2xl font-semibold">Browsers</h1>
              <div className="flex gap-2">
                {embedButton}
                {createButton}
              </div>
            </div>
            <p className="text-sm text-muted-foreground">
              Reuse a live browser across agent runs. You’re billed while it’s
              open.
            </p>
          </header>
          {embedRows}
          {isLoading ? (
            <PhoneListSkeleton />
          ) : isError ? (
            <PhoneListMessage>
              <p>Couldn’t load browser sessions.</p>
              <Button
                className="mt-3 h-11"
                variant="secondary"
                onClick={() => refetch()}
              >
                Retry
              </Button>
            </PhoneListMessage>
          ) : browserSessions.length ? (
            <PhoneList>
              {browserSessions.map((session) => (
                <BrowserSessionCard
                  key={session.browser_session_id}
                  session={session}
                />
              ))}
            </PhoneList>
          ) : (
            <PhoneListMessage>No browser sessions found.</PhoneListMessage>
          )}
          {(page > 1 || !isNextDisabled) && (
            <SimplePagination
              page={page}
              hasNext={!isNextDisabled}
              onPageChange={(nextPage) =>
                setParamPatch({ page: String(nextPage) })
              }
            />
          )}
          <Dialog open={isDrawerOpen} onOpenChange={setIsDrawerOpen}>
            <DialogContent aria-describedby={undefined} className="px-4">
              <DialogTitle className="text-center">
                Create Browser Session
              </DialogTitle>
              {sessionForm}
            </DialogContent>
          </Dialog>
        </>
      ) : (
        <>
          <div className="space-y-2">
            <div className="flex items-center gap-2">
              <GlobeIcon className="size-6" />
              <h1 className="text-2xl">Browsers</h1>
            </div>
            <p className="text-sm leading-6 text-muted-foreground">
              Live browser instances you can drive interactively or attach to
              agent runs. They stay warm between runs — best for fast,
              back-to-back runs as the same user. You're billed while a browser
              is alive.
            </p>
          </div>

          <div className="space-y-4">
            <div className="flex justify-end">
              <div className="flex gap-4">
                {embedButton}
                {createButton}
              </div>
            </div>
            {embedRows}
            <div>
              <Table className="min-w-[960px] table-fixed">
                <TableHeader>
                  <TableRow>
                    <TableHead
                      className={cn(
                        "truncate",
                        showCreator ? "w-[25%]" : "w-[31%]",
                      )}
                    >
                      ID
                    </TableHead>
                    <TableHead className="w-[8%] truncate">Open</TableHead>
                    <TableHead className="w-[15%]">
                      <span className="inline-flex items-center gap-1.5">
                        Occupied
                        <HelpTooltip
                          className="inline"
                          content="Browser is busy running a task or agent"
                        />
                      </span>
                    </TableHead>
                    {showCreator && (
                      <TableHead className="w-[14%] truncate">
                        Created by
                      </TableHead>
                    )}
                    <TableHead className="w-[12%] truncate">Started</TableHead>
                    <TableHead className="w-[12%] truncate">Timeout</TableHead>
                    <TableHead
                      className={cn(
                        "truncate",
                        showCreator ? "w-[14%]" : "w-[22%]",
                      )}
                    >
                      CDP URL
                    </TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {isLoading ? (
                    <TableMessageRow colSpan={columnCount}>
                      Loading browsers…
                    </TableMessageRow>
                  ) : browserSessions?.length === 0 ? (
                    <TableMessageRow colSpan={columnCount}>
                      No browser sessions found
                    </TableMessageRow>
                  ) : (
                    browserSessions?.map((browserSession) => {
                      const isOpen = sessionIsOpen(browserSession);
                      const startedAtDate = toDate(
                        browserSession.started_at ?? "",
                        null,
                      );
                      const ago = startedAtDate ? (
                        formatMs(Date.now() - startedAtDate.getTime()).ago
                      ) : (
                        <span className="opacity-50">never</span>
                      );
                      const cdpUrl = browserSession.browser_address;

                      return (
                        <TableRow
                          key={browserSession.browser_session_id}
                          className="cursor-pointer"
                          onClick={(e) => {
                            handleRowClick(
                              e,
                              browserSession.browser_session_id,
                            );
                          }}
                        >
                          <TableCell>
                            <div className="flex items-center font-mono text-xs">
                              <div className="truncate text-muted-foreground">
                                {browserSession.browser_session_id}
                              </div>
                              <CopyButton
                                className="opacity-60 hover:opacity-100"
                                value={browserSession.browser_session_id}
                                ariaLabel="Copy session ID"
                              />
                            </div>
                          </TableCell>
                          <TableCell>{isOpen ? <Yes /> : <No />}</TableCell>
                          <TableCell>
                            {browserSession.runnable_id ? <Yes /> : <No />}
                          </TableCell>
                          {showCreator && (
                            <TableCell>
                              <WorkflowCreatorLabel
                                createdBy={browserSession.created_by}
                              />
                            </TableCell>
                          )}
                          <TableCell
                            className="text-muted-foreground"
                            title={
                              browserSession.started_at
                                ? basicTimeFormat(browserSession.started_at)
                                : "not started"
                            }
                          >
                            {ago}
                          </TableCell>
                          <TableCell className="tabular-nums text-muted-foreground">
                            {browserSession.timeout
                              ? `${browserSession.timeout}m`
                              : null}
                          </TableCell>
                          <TableCell>
                            <div className="flex items-center font-mono text-xs">
                              <div className="truncate text-muted-foreground">
                                {cdpUrl}
                              </div>
                              {cdpUrl ? (
                                <CopyButton
                                  className="opacity-75 hover:opacity-100"
                                  value={cdpUrl}
                                  ariaLabel="Copy CDP URL"
                                />
                              ) : null}
                            </div>
                          </TableCell>
                        </TableRow>
                      );
                    })
                  )}
                </TableBody>
              </Table>
              <div className="relative flex flex-col items-center gap-2 px-3 py-3 sm:block">
                <div className="flex items-center gap-2 text-sm sm:absolute sm:left-3 sm:top-1/2 sm:-translate-y-1/2">
                  <span className="text-slate-400">Items per page</span>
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
              </div>
            </div>
          </div>

          {/* create new session options */}
          <Drawer
            direction="right"
            open={isDrawerOpen}
            onOpenChange={setIsDrawerOpen}
          >
            <DrawerContent className="bottom-2 right-0 top-2 mt-0 h-full w-96 rounded border-0 p-6">
              <DrawerHeader>
                <DrawerTitle>Create Browser Session</DrawerTitle>
                <DrawerDescription>
                  Create a new browser session to interact with websites, or run
                  agents in.
                  {sessionForm}
                </DrawerDescription>
              </DrawerHeader>
            </DrawerContent>
          </Drawer>
        </>
      )}
      {canEmbed && (
        <BrowserEmbedDialog
          form={embedForm}
          onClose={() => setEmbedForm(null)}
          target={turnOffTarget}
          setTarget={setTurnOffTarget}
        />
      )}
    </div>
  );
}

function BrowserSessions() {
  return (
    <CreatorDirectoryBoundary>
      <BrowserSessionsContent />
    </CreatorDirectoryBoundary>
  );
}

export { BrowserSessions };
