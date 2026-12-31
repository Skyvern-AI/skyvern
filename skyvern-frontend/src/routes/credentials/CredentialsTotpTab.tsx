import { useIsBelowMd } from "@/hooks/useIsBelowMd";
import { useForwardingCapability } from "@/hooks/useEmailForwarding";
import { ForwardingInbox } from "@/components/emailForwarding/ForwardingInbox";
import {
  PhoneCard,
  PhoneCardIcon,
  PhoneCardMeta,
  PhoneList,
  PhoneListMessage,
  PhoneListSkeleton,
} from "@/components/phone/PhoneList";
import { PHONE_FILTER_ROW } from "@/components/phone/phoneStyles";
import { TableSearchInput } from "@/components/TableSearchInput";
import { RowActionsKebab, type RowActionItem } from "@/components/RowActions";
import { copyRowAction } from "@/routes/browserSessions/copyRowAction";
import {
  Dialog,
  DialogContent,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { cn } from "@/util/utils";
import { useContext, useMemo, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate } from "react-router-dom";
import {
  ArrowRightIcon,
  ExternalLinkIcon,
  Link2Icon,
  LockClosedIcon,
  EnvelopeClosedIcon,
  PaperPlaneIcon,
} from "@radix-ui/react-icons";
import { PushTotpCodeForm } from "@/components/PushTotpCodeForm";
import { usePushTotpDraft } from "@/components/usePushTotpDraft";
import { useTotpCodesQuery } from "@/hooks/useTotpCodesQuery";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Button } from "@/components/ui/button";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { Badge } from "@/components/ui/badge";
import {
  OtpType,
  type OtpType as OtpTypeValue,
  type TotpCode,
} from "@/api/types";
import { Skeleton } from "@/components/ui/skeleton";
import {
  basicLocalTimeFormat,
  basicTimeFormat,
  compactLocalDateTime,
} from "@/util/timeFormat";
import { GmailIcon } from "@/components/icons/GmailIcon";
import { OutlookIcon } from "@/components/icons/OutlookIcon";
import CloudContext from "@/store/CloudContext";
import { safeHttpUrl } from "@/util/httpUrl";

type OtpTypeFilter = "all" | OtpTypeValue;
type CredentialsTotpTabVariant = "twoFactor" | "magicLink";
type OpenInbox = ((addressId: string) => void) | null;

type Props = {
  variant?: CredentialsTotpTabVariant;
};

const LIMIT_OPTIONS = [25, 50, 100] as const;

function otpTypeLabel(otpType: OtpTypeValue | null): string {
  switch (otpType) {
    case OtpType.Totp:
      return "Numeric code";
    case OtpType.MagicLink:
      return "Magic link";
    default:
      return "unknown";
  }
}

function renderOpenInbox(code: TotpCode, onOpenInbox: OpenInbox) {
  const addressId = code.forwarding_address_id;
  if (!addressId || !onOpenInbox) {
    return null;
  }
  return (
    <Button
      type="button"
      variant="outline"
      size="sm"
      className="ml-2"
      onClick={() => onOpenInbox(addressId)}
    >
      Open inbox
    </Button>
  );
}

function renderCodeContent(code: TotpCode) {
  if (code.forwarding_address_id) {
    return (
      <span className="whitespace-nowrap font-normal text-muted-foreground">
        No code yet
      </span>
    );
  }
  if (!code.code) {
    return null;
  }
  if (code.otp_type === OtpType.MagicLink) {
    const href = safeHttpUrl(code.code);
    if (!href) {
      return (
        <span className="block max-w-xs truncate" title={code.code}>
          {code.code}
        </span>
      );
    }
    return (
      <a
        href={href}
        target="_blank"
        rel="noopener noreferrer"
        className="text-blue-400 underline underline-offset-2 hover:text-blue-300"
      >
        Open magic link
      </a>
    );
  }
  return code.code;
}

function VerificationCard({
  code,
  onOpenInbox,
}: {
  code: TotpCode;
  onOpenInbox: OpenInbox;
}) {
  const navigate = useNavigate();
  const magicLink = code.otp_type === OtpType.MagicLink;
  const Icon = code.forwarding_address_id
    ? EnvelopeClosedIcon
    : magicLink
      ? Link2Icon
      : LockClosedIcon;
  const title =
    code.totp_identifier || (magicLink ? "Magic link" : "Verification code");
  const href = magicLink && code.code ? safeHttpUrl(code.code) : null;
  const actions: RowActionItem[] = [];
  if (href) {
    actions.push({
      kind: "item",
      label: "Open magic link",
      icon: <ExternalLinkIcon className="mr-2 size-4" />,
      onSelect: () => window.open(href, "_blank", "noopener,noreferrer"),
    });
  }
  if (code.code) {
    actions.push(
      copyRowAction(magicLink ? "Copy magic link" : "Copy code", code.code),
    );
  }
  if (code.workflow_run_id) {
    actions.push({
      kind: "item",
      label: "Open agent run",
      icon: <ArrowRightIcon className="mr-2 size-4" />,
      onSelect: () => navigate(`/runs/${code.workflow_run_id}`),
    });
  }
  return (
    <PhoneCard
      title={title}
      className="[&_.line-clamp-2]:line-clamp-none"
      leading={
        <PhoneCardIcon>
          <Icon className="size-[18px]" />
        </PhoneCardIcon>
      }
      trailing={
        actions.length ? (
          <RowActionsKebab ariaLabel={`Actions for ${title}`} items={actions} />
        ) : null
      }
    >
      {(code.code || code.forwarding_address_id) && (
        <div className="min-w-0 font-semibold text-foreground [overflow-wrap:anywhere] [&>a]:inline-flex [&>a]:min-h-10 [&>a]:items-center [&>span]:max-w-full [&_button]:min-h-10">
          {renderCodeContent(code)}
          {renderOpenInbox(code, onOpenInbox)}
        </div>
      )}
      <PhoneCardMeta>
        {!code.forwarding_address_id && (
          <span className="font-medium text-foreground/80">
            {otpTypeLabel(code.otp_type)}
          </span>
        )}
        <span>{compactLocalDateTime(code.created_at)}</span>
      </PhoneCardMeta>
      {(code.source || code.expired_at) && (
        <div className="[overflow-wrap:anywhere]">
          {code.source}
          {code.source && code.expired_at && " · "}
          {code.expired_at && (
            <>Expires {compactLocalDateTime(code.expired_at)}</>
          )}
        </div>
      )}
    </PhoneCard>
  );
}

function CredentialsTotpTab({ variant = "twoFactor" }: Props) {
  const isPhone = useIsBelowMd();
  const [pushOpen, setPushOpen] = useState(false);
  const [inboxAddressId, setInboxAddressId] = useState<string | null>(null);
  const canReadInbox = useForwardingCapability("read");
  const onOpenInbox = canReadInbox ? setInboxAddressId : null;
  const isCloud = useContext(CloudContext);
  const [identifierFilter, setIdentifierFilter] = useState("");
  const [otpTypeFilter, setOtpTypeFilter] = useState<OtpTypeFilter>("all");
  const [limit, setLimit] = useState<(typeof LIMIT_OPTIONS)[number]>(50);
  const pushDraft = usePushTotpDraft();

  const isMagicLink = variant === "magicLink";
  const effectivePushOtpType = isMagicLink
    ? OtpType.MagicLink
    : pushDraft.otpType;
  const isPushMagicLink = effectivePushOtpType === OtpType.MagicLink;
  const variantArtifactPlural = isMagicLink ? "magic links" : "codes";
  const automaticInboxArtifact = isMagicLink
    ? variantArtifactPlural
    : "verification codes and magic links";
  const inboxProviders = isCloud ? "Gmail or Outlook" : "Gmail";
  const automaticInboxDescription = `Skyvern can find ${automaticInboxArtifact} in a connected ${inboxProviders} inbox without manual forwarding.`;

  const queryClient = useQueryClient();

  const queryParams = useMemo(() => {
    return {
      totp_identifier: identifierFilter.trim() || undefined,
      otp_type: isMagicLink
        ? OtpType.MagicLink
        : otpTypeFilter === "all"
          ? undefined
          : otpTypeFilter,
      limit,
    };
  }, [identifierFilter, isMagicLink, limit, otpTypeFilter]);

  const {
    data,
    isLoading: isAsking,
    errorUpdateCount,
    isFeatureUnavailable,
    isError,
    isCredentialAccountMissing,
  } = useTotpCodesQuery({
    params: queryParams,
  });

  // TanStack Query drops the error while it repeats a failed first load.
  const asksAgain = isAsking && errorUpdateCount > 0;
  const isLoading = isAsking && !asksAgain;
  const loadFailed = (isError || asksAgain) && !isCredentialAccountMissing;
  const codes = loadFailed || !data ? [] : data;
  const hasFilters =
    identifierFilter.trim() !== "" || otpTypeFilter !== "all" || limit !== 50;

  const openInboxId = canReadInbox ? inboxAddressId : null;
  const inboxDialog = (
    <Dialog
      open={openInboxId !== null}
      onOpenChange={(open) => !open && setInboxAddressId(null)}
    >
      <DialogContent
        aria-describedby={undefined}
        className="max-h-[85vh] max-w-3xl overflow-y-auto max-md:[overflow-wrap:anywhere] max-md:[&_.text-xs]:text-[13px] max-md:[&_button]:min-h-11"
      >
        <DialogTitle>Forwarding inbox</DialogTitle>
        {openInboxId && <ForwardingInbox addressId={openInboxId} />}
      </DialogContent>
    </Dialog>
  );

  const pushForm = (
    <PushTotpCodeForm
      className={
        isPhone
          ? "[&_.text-xs]:text-[13px] [&_button[role=combobox]]:w-full [&_button[type=submit]]:h-11 [&_button[type=submit]]:w-full [&_button]:min-h-11 [&_input]:h-11"
          : "mt-4"
      }
      fixedOtpType={isMagicLink ? OtpType.MagicLink : undefined}
      showAdvancedFields
      draft={pushDraft}
      onSuccess={() => {
        void queryClient.invalidateQueries({ queryKey: ["totpCodes"] });
        if (isPhone) setPushOpen(false);
      }}
    />
  );
  if (isPhone) {
    return (
      <div className="space-y-3">
        <div className="grid grid-cols-2 gap-2">
          <Dialog open={pushOpen} onOpenChange={setPushOpen}>
            <DialogTrigger asChild>
              <Button variant="secondary" className="h-11 gap-2 px-2">
                <PaperPlaneIcon />
                {isMagicLink ? "Push magic link" : "Push 2FA code"}
              </Button>
            </DialogTrigger>
            <DialogContent aria-describedby={undefined} className="px-4">
              <DialogTitle className="text-center">
                {isPushMagicLink ? "Push a Magic Link" : "Push a 2FA Code"}
              </DialogTitle>
              {pushForm}
            </DialogContent>
          </Dialog>
          <Button variant="outline" asChild className="h-11 gap-2 px-2">
            <Link to="/integrations">
              <EnvelopeClosedIcon />
              Connect inbox
            </Link>
          </Button>
        </div>
        <div className="space-y-2">
          <TableSearchInput
            value={identifierFilter}
            onChange={setIdentifierFilter}
            placeholder="Filter by email or phone"
            className="w-full"
          />
          <div className={cn("flex gap-2", PHONE_FILTER_ROW)}>
            {!isMagicLink && (
              <Select
                value={otpTypeFilter}
                onValueChange={(value: OtpTypeFilter) =>
                  setOtpTypeFilter(value)
                }
              >
                <SelectTrigger
                  aria-label="Filter by type"
                  className="w-auto gap-2"
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent className="[&_[role=option]]:min-h-11">
                  <SelectItem value="all">All types</SelectItem>
                  <SelectItem value={OtpType.Totp}>Numeric code</SelectItem>
                  <SelectItem value={OtpType.MagicLink}>Magic link</SelectItem>
                </SelectContent>
              </Select>
            )}
            <Select
              value={String(limit)}
              onValueChange={(value) =>
                setLimit(Number(value) as (typeof LIMIT_OPTIONS)[number])
              }
            >
              <SelectTrigger aria-label="Result limit" className="w-auto gap-2">
                <SelectValue />
              </SelectTrigger>
              <SelectContent className="[&_[role=option]]:min-h-11">
                {LIMIT_OPTIONS.map((option) => (
                  <SelectItem value={String(option)} key={option}>
                    Last {option}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
            {hasFilters && (
              <Button
                variant="ghost"
                onClick={() => {
                  setIdentifierFilter("");
                  setOtpTypeFilter("all");
                  setLimit(50);
                }}
              >
                Clear filters
              </Button>
            )}
          </div>
        </div>
        {isLoading ? (
          <PhoneListSkeleton />
        ) : isFeatureUnavailable || loadFailed ? (
          <PhoneListMessage>
            Couldn’t load {variantArtifactPlural}.
          </PhoneListMessage>
        ) : !codes.length ? (
          <PhoneListMessage>
            {hasFilters
              ? `No matching ${variantArtifactPlural}.`
              : `No ${variantArtifactPlural} yet.`}
          </PhoneListMessage>
        ) : (
          <PhoneList>
            {codes.map((code) => (
              <VerificationCard
                key={code.totp_code_id}
                code={code}
                onOpenInbox={onOpenInbox}
              />
            ))}
          </PhoneList>
        )}
        {inboxDialog}
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <div className="rounded-lg border border-slate-700 bg-slate-elevation1 p-5">
        <div className="flex flex-col gap-4 md:flex-row md:items-center md:justify-between">
          <div className="flex items-start gap-3">
            <div className="flex h-10 shrink-0 items-center justify-center gap-0.5 rounded-md border border-neutral-200 bg-white px-1.5 dark:border-slate-700">
              <GmailIcon className={isCloud ? "size-6" : "size-7"} />
              {isCloud && <OutlookIcon className="size-6" />}
            </div>
            <div>
              <h2 className="text-base font-semibold">
                {isMagicLink
                  ? "Automatic magic links from your inbox"
                  : "Automatic 2FA from your inbox"}
              </h2>
              <p className="mt-1 max-w-2xl text-sm text-neutral-600 dark:text-slate-400">
                {automaticInboxDescription}
              </p>
            </div>
          </div>
          <Button asChild size="sm" className="shrink-0">
            <Link to="/integrations">
              Connect an inbox <ArrowRightIcon className="ml-1.5 size-4" />
            </Link>
          </Button>
        </div>
      </div>

      <div className="rounded-lg border border-slate-700 bg-slate-elevation1 p-6">
        <h2 className="text-lg font-semibold">
          {isPushMagicLink ? "Push a Magic Link" : "Push a 2FA Code"}
        </h2>
        <p className="mt-1 text-sm text-neutral-600 dark:text-slate-400">
          {isPushMagicLink
            ? "Paste the magic link message you received. Skyvern extracts the link and attaches it to the relevant run."
            : "Paste the verification message you received. Skyvern extracts the code and attaches it to the relevant run."}
        </p>
        <p className="mt-2 text-sm text-neutral-600 dark:text-slate-400">
          {`Prefer to send ${isPushMagicLink ? "magic links" : "codes"} programmatically? See the `}
          <a
            href="https://docs.skyvern.com/api-reference/credentials/send-totp-code"
            target="_blank"
            rel="noopener noreferrer"
            className="text-blue-400 underline hover:text-blue-300"
          >
            API documentation
          </a>
          .
        </p>
        {pushForm}
      </div>

      <div className="space-y-4">
        <div className="flex flex-col gap-4 md:flex-row md:items-end md:justify-between">
          <div className="flex flex-wrap gap-4">
            <div className="space-y-1">
              <Label htmlFor="totp-identifier-filter">Identifier</Label>
              <Input
                id="totp-identifier-filter"
                placeholder="Filter by email or phone"
                value={identifierFilter}
                onChange={(event) => setIdentifierFilter(event.target.value)}
              />
            </div>
            {!isMagicLink && (
              <div className="space-y-1">
                <Label htmlFor="totp-type-filter">OTP Type</Label>
                <Select
                  value={otpTypeFilter}
                  onValueChange={(value: OtpTypeFilter) =>
                    setOtpTypeFilter(value)
                  }
                >
                  <SelectTrigger id="totp-type-filter" className="w-40">
                    <SelectValue placeholder="All types" />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="all">All types</SelectItem>
                    <SelectItem value={OtpType.Totp}>Numeric code</SelectItem>
                    <SelectItem value={OtpType.MagicLink}>
                      Magic link
                    </SelectItem>
                  </SelectContent>
                </Select>
              </div>
            )}
            <div className="space-y-1">
              <Label htmlFor="totp-limit-filter">Limit</Label>
              <Select
                value={String(limit)}
                onValueChange={(value) =>
                  setLimit(Number(value) as (typeof LIMIT_OPTIONS)[number])
                }
              >
                <SelectTrigger id="totp-limit-filter" className="w-32">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {LIMIT_OPTIONS.map((option) => (
                    <SelectItem key={option} value={String(option)}>
                      {option}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
          </div>

          <Button
            variant="ghost"
            size="sm"
            onClick={() => {
              setIdentifierFilter("");
              setOtpTypeFilter("all");
              setLimit(50);
            }}
            disabled={!hasFilters}
          >
            Clear filters
          </Button>
        </div>

        {isFeatureUnavailable && (
          <Alert variant="destructive">
            <AlertTitle>
              {isMagicLink
                ? "Magic link listing unavailable"
                : "2FA listing unavailable"}
            </AlertTitle>
            <AlertDescription>
              Upgrade the backend to include{" "}
              <code>GET /v1/credentials/totp</code>. Once available, this tab
              will automatically populate with {variantArtifactPlural}.
            </AlertDescription>
          </Alert>
        )}

        {!isFeatureUnavailable && (
          <div>
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead className="w-[220px]">Identifier</TableHead>
                  <TableHead>Verification</TableHead>
                  <TableHead>Source</TableHead>
                  <TableHead>Agent run</TableHead>
                  <TableHead>Created</TableHead>
                  <TableHead>Expires</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {isLoading ? (
                  <TableRow>
                    <TableCell colSpan={6}>
                      <div className="space-y-2 p-2">
                        <Skeleton className="h-6 w-full" />
                        <Skeleton className="h-6 w-full" />
                        <Skeleton className="h-6 w-3/4" />
                      </div>
                    </TableCell>
                  </TableRow>
                ) : null}

                {!isLoading && codes.length === 0 ? (
                  <TableRow>
                    <TableCell
                      colSpan={6}
                      className="text-center text-sm text-neutral-600 dark:text-slate-300"
                    >
                      {loadFailed
                        ? `Couldn’t load ${variantArtifactPlural}.`
                        : isMagicLink
                          ? "No magic links yet. Paste a magic link message above or connect an email account."
                          : "No 2FA codes yet. Paste a verification message above or configure automatic forwarding."}
                    </TableCell>
                  </TableRow>
                ) : null}

                {!isLoading &&
                  codes.map((code) => (
                    <TableRow key={code.totp_code_id}>
                      <TableCell className="font-mono text-xs">
                        {code.totp_identifier}
                      </TableCell>
                      <TableCell className="font-semibold">
                        {renderCodeContent(code)}
                      </TableCell>
                      <TableCell>
                        {!code.forwarding_address_id && (
                          <Badge variant="outline">
                            {otpTypeLabel(code.otp_type)}
                          </Badge>
                        )}
                        {code.source ? (
                          <span
                            className={cn(
                              "text-xs text-neutral-600 dark:text-slate-400",
                              !code.forwarding_address_id && "ml-2",
                            )}
                          >
                            {code.source}
                          </span>
                        ) : null}
                        {renderOpenInbox(code, onOpenInbox)}
                      </TableCell>
                      <TableCell className="text-xs">
                        {code.workflow_run_id}
                      </TableCell>
                      <TableCell
                        className="text-xs"
                        title={basicTimeFormat(code.created_at)}
                      >
                        {basicLocalTimeFormat(code.created_at)}
                      </TableCell>
                      <TableCell
                        className="text-xs"
                        title={
                          code.expired_at
                            ? basicTimeFormat(code.expired_at)
                            : undefined
                        }
                      >
                        {code.expired_at
                          ? basicLocalTimeFormat(code.expired_at)
                          : null}
                      </TableCell>
                    </TableRow>
                  ))}
              </TableBody>
            </Table>
          </div>
        )}
      </div>
      {inboxDialog}
    </div>
  );
}

export { CredentialsTotpTab };
