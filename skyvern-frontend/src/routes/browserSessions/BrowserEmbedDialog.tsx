import { ChevronRightIcon } from "@radix-ui/react-icons";
import {
  useIsMutating,
  useMutation,
  useQueryClient,
} from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";

import { getClient } from "@/api/AxiosClient";
import {
  BROWSER_SESSION_MAX_TIMEOUT_MINUTES,
  BROWSER_SESSION_MIN_TIMEOUT_MINUTES,
} from "@/api/types";
import { PHONE_SWITCH_HIT_AREA } from "@/components/phone/phoneStyles";
import { Button } from "@/components/ui/button";
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from "@/components/ui/collapsible";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";
import { toast } from "@/components/ui/use-toast";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { copyText } from "@/util/copyText";
import {
  browsingHosts,
  embedAllow,
  embedError,
  embedFrame,
  embedQueryKey,
  parentOrigin,
  type BrowserEmbed,
} from "./browserEmbeds";

type EmbedField = "address" | "sites" | "limit" | "minutes";

const saveKey = ["save_browser_embed"];

function EmbedForm({
  embed,
  onSaved,
}: {
  embed: BrowserEmbed | null;
  onSaved: (embed: BrowserEmbed) => void;
}) {
  const credentials = useCredentialGetter();
  const queryClient = useQueryClient();
  const [address, setAddress] = useState("");
  const [sites, setSites] = useState(
    embed?.allowed_browsing_hosts.join("\n") ?? "",
  );
  const [uploads, setUploads] = useState(embed?.allow_file_uploads ?? true);
  const [limit, setLimit] = useState(String(embed?.max_open_browsers ?? 25));
  const [minutes, setMinutes] = useState(
    String(embed?.browser_minutes ?? BROWSER_SESSION_MAX_TIMEOUT_MINUTES),
  );
  const [limitsOpen, setLimitsOpen] = useState(!!embed);
  const [error, setError] = useState<{
    field?: EmbedField;
    message: string;
  } | null>(null);

  useEffect(() => {
    if (error?.field) document.getElementById(`embed-${error.field}`)?.focus();
  }, [error]);

  function invalid(field: EmbedField, message: string) {
    if (field !== "address") setLimitsOpen(true);
    setError({ field, message });
  }

  function fieldProps(field: EmbedField) {
    const hasError = error?.field === field;
    return {
      id: `embed-${field}`,
      "aria-invalid": hasError,
      "aria-describedby": hasError ? "embed-error" : undefined,
    };
  }

  function errorLine(field?: EmbedField) {
    if (!error || error.field !== field) return null;
    return (
      <p
        id="embed-error"
        role="alert"
        className="text-sm text-destructive-text [overflow-wrap:anywhere]"
      >
        {error.message}
      </p>
    );
  }

  const save = useMutation({
    mutationKey: saveKey,
    mutationFn: async (settings: {
      parent_origin?: string;
      allowed_browsing_hosts: string[];
      allow_file_uploads: boolean;
      max_open_browsers: number;
      browser_minutes: number;
    }) => {
      const client = await getClient(credentials, "sans-api-v1");
      if (embed) {
        // Another admin may have changed the other settings meanwhile.
        const changes = Object.entries(settings).filter(
          ([name, value]) =>
            String(value) !== String(embed[name as keyof BrowserEmbed]),
        );
        if (!changes.length) return embed;
        const id = encodeURIComponent(embed.browser_embed_id);
        return (
          await client.patch<BrowserEmbed>(
            `/browser_embeds/${id}`,
            Object.fromEntries(changes),
          )
        ).data;
      }
      return (await client.post<BrowserEmbed>("/browser_embeds", settings))
        .data;
    },
    onSuccess: (saved) => {
      queryClient.setQueryData<BrowserEmbed[]>(embedQueryKey, (rows) => {
        if (!rows) return undefined;
        if (!embed) return [saved, ...rows];
        return rows.map((row) =>
          row.browser_embed_id === saved.browser_embed_id ? saved : row,
        );
      });
      if (embed && saved !== embed)
        toast({ title: "Changes saved", variant: "success" });
    },
    onError: (cause) => setError({ message: embedError(cause) }),
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: embedQueryKey });
    },
  });

  function submit(event: React.FormEvent) {
    event.preventDefault();
    const origin = embed?.parent_origin ?? parentOrigin(address);
    const { hosts, wrong } = browsingHosts(sites);
    if (!origin)
      return invalid(
        "address",
        "Enter a website address that uses HTTPS, such as https://tool.example.com.",
      );
    if (wrong)
      return invalid(
        "sites",
        `"${wrong}" isn't a website such as example.com or *.example.com.`,
      );
    if (hosts.length > 200)
      return invalid("sites", "Enter up to 200 websites.");
    if (!Number.isInteger(+limit) || +limit < 1)
      return invalid(
        "limit",
        "Enter a whole number of at least 1 for open browsers.",
      );
    if (
      !Number.isInteger(+minutes) ||
      +minutes < BROWSER_SESSION_MIN_TIMEOUT_MINUTES ||
      +minutes > BROWSER_SESSION_MAX_TIMEOUT_MINUTES
    )
      return invalid(
        "minutes",
        `Enter a whole number from ${BROWSER_SESSION_MIN_TIMEOUT_MINUTES} to ${BROWSER_SESSION_MAX_TIMEOUT_MINUTES} for minutes.`,
      );
    setError(null);
    save.mutate(
      {
        ...(embed ? {} : { parent_origin: origin }),
        allowed_browsing_hosts: hosts,
        allow_file_uploads: uploads,
        max_open_browsers: +limit,
        browser_minutes: +minutes,
      },
      { onSuccess: onSaved },
    );
  }

  return (
    <form
      onSubmit={submit}
      onChange={() => setError(null)}
      noValidate
      className="space-y-4"
    >
      <fieldset
        disabled={save.isPending}
        className="min-w-0 space-y-3 max-md:[&_input]:h-11"
      >
        {!embed && (
          <div className="space-y-2">
            <Label htmlFor="embed-address">Your website's address</Label>
            <Input
              {...fieldProps("address")}
              value={address}
              onChange={(event) => setAddress(event.target.value)}
              placeholder="https://tool.example.com"
              autoCapitalize="none"
              inputMode="url"
            />
            {errorLine("address")}
          </div>
        )}
        <Collapsible open={limitsOpen} onOpenChange={setLimitsOpen}>
          {!embed && (
            <CollapsibleTrigger asChild>
              <button
                type="button"
                className="group flex items-center gap-1 text-sm text-muted-foreground hover:text-foreground max-md:min-h-11"
              >
                <ChevronRightIcon className="size-4 group-data-[state=open]:rotate-90" />
                Limits
              </button>
            </CollapsibleTrigger>
          )}
          <CollapsibleContent className={`space-y-4 ${embed ? "" : "pt-3"}`}>
            <div className="space-y-2">
              <Label htmlFor="embed-sites">Websites people may open</Label>
              <Textarea
                {...fieldProps("sites")}
                value={sites}
                onChange={(event) => setSites(event.target.value)}
                placeholder="Leave blank for any website."
                className={embed ? "h-60" : undefined}
              />
              {errorLine("sites")}
              <p className="text-sm text-muted-foreground">
                Use commas or put each website on a separate line.
                {embed &&
                  " An open browser uses the new list after its page is reloaded."}
              </p>
            </div>
            <div className="flex items-center justify-between max-md:min-h-11">
              <Label htmlFor="embed-uploads">File uploads</Label>
              <Switch
                id="embed-uploads"
                checked={uploads}
                onCheckedChange={(checked) => {
                  setUploads(checked);
                  setError(null);
                }}
                className={PHONE_SWITCH_HIT_AREA}
              />
            </div>
            <div className="flex items-center justify-between gap-2">
              <Label htmlFor="embed-limit">Open browsers at once</Label>
              <Input
                className="w-24 tabular-nums"
                {...fieldProps("limit")}
                type="number"
                min={1}
                value={limit}
                onChange={(event) => setLimit(event.target.value)}
              />
            </div>
            {errorLine("limit")}
            <div className="flex items-center justify-between gap-2">
              <Label htmlFor="embed-minutes">Minutes for each browser</Label>
              <Input
                className="w-24 tabular-nums"
                {...fieldProps("minutes")}
                type="number"
                min={BROWSER_SESSION_MIN_TIMEOUT_MINUTES}
                max={BROWSER_SESSION_MAX_TIMEOUT_MINUTES}
                value={minutes}
                onChange={(event) => setMinutes(event.target.value)}
              />
            </div>
            {errorLine("minutes")}
          </CollapsibleContent>
        </Collapsible>
      </fieldset>
      {errorLine()}
      <DialogFooter>
        <Button type="submit" disabled={save.isPending}>
          {embed ? "Save" : "Create"}
        </Button>
      </DialogFooter>
    </form>
  );
}

function CopyLine({ line }: { line: string }) {
  const [copied, setCopied] = useState(false);
  useEffect(() => {
    if (!copied) return;
    const timer = setTimeout(() => setCopied(false), 2000);
    return () => clearTimeout(timer);
  }, [copied]);

  async function copy() {
    if (await copyText(line)) setCopied(true);
    else toast({ title: "Copy failed", variant: "destructive" });
  }

  return (
    <div className="flex min-w-0 items-center gap-2 max-md:flex-col">
      <Input
        aria-label="Browser embed"
        readOnly
        value={line}
        className="min-w-0 font-mono text-xs max-md:h-11"
      />
      <Button
        variant="secondary"
        className="w-24 shrink-0 max-md:h-11 max-md:w-full"
        onClick={copy}
      >
        {copied ? "Copied" : "Copy line"}
      </Button>
    </div>
  );
}

type Props = {
  form: "new" | BrowserEmbed | null;
  onClose: () => void;
  target: BrowserEmbed | null;
  setTarget: (value: BrowserEmbed | null) => void;
};

export function BrowserEmbedDialog({
  form,
  onClose,
  target,
  setTarget,
}: Props) {
  const credentials = useCredentialGetter();
  const queryClient = useQueryClient();
  const [created, setCreated] = useState<BrowserEmbed | null>(null);
  const frame = created && embedFrame(created.browser_embed_id);
  const lastOrigin = useRef("");
  if (target) lastOrigin.current = target.parent_origin;
  const saving = useIsMutating({ mutationKey: saveKey }) > 0;
  const lastForm = useRef(form);
  if (form) lastForm.current = form;
  const embed = lastForm.current === "new" ? null : lastForm.current;
  const turnOff = useMutation({
    mutationFn: async (embed: BrowserEmbed) => {
      const client = await getClient(credentials, "sans-api-v1");
      await client.post(
        `/browser_embeds/${encodeURIComponent(embed.browser_embed_id)}/turn_off`,
      );
    },
    onSuccess: (_, embed) => {
      queryClient.setQueryData<BrowserEmbed[]>(embedQueryKey, (rows) =>
        rows?.filter((row) => row.browser_embed_id !== embed.browser_embed_id),
      );
      void queryClient.invalidateQueries({ queryKey: embedQueryKey });
      setTarget(null);
      onClose();
    },
  });
  function cancel() {
    if (turnOff.isPending) return;
    turnOff.reset();
    setTarget(null);
  }
  return (
    <>
      <Dialog open={!!form} onOpenChange={() => !saving && onClose()}>
        <DialogContent
          aria-describedby={undefined}
          onCloseAutoFocus={() => setCreated(null)}
          className={`max-h-[92dvh] grid-cols-1 overflow-y-auto ${created ? "max-w-5xl" : ""}`}
        >
          <DialogTitle className="pr-6 leading-snug">
            {embed
              ? `Edit the browser for ${embed.parent_origin}`
              : "Put a Skyvern browser into your own page"}
          </DialogTitle>
          {created && frame ? (
            <>
              <CopyLine line={frame.line} />
              <iframe
                src={frame.src}
                allow={embedAllow}
                title="Browser"
                className="h-[min(560px,60dvh)] w-full rounded-md border max-md:h-[40dvh]"
              />
              <p className="text-sm text-muted-foreground [overflow-wrap:anywhere]">
                Anybody who can open a page at{" "}
                {new URL(created.parent_origin).host} can use this browser. Each
                open one counts as browser hours.
              </p>
              <DialogFooter>
                <Button
                  variant="secondary"
                  className="text-destructive-text"
                  onClick={() => setTarget(created)}
                >
                  Turn off
                </Button>
              </DialogFooter>
            </>
          ) : (
            <EmbedForm
              key={embed?.browser_embed_id}
              embed={embed}
              onSaved={embed ? onClose : setCreated}
            />
          )}
        </DialogContent>
      </Dialog>
      <Dialog open={!!target} onOpenChange={cancel}>
        <DialogContent>
          <DialogTitle className="pr-6 leading-snug">
            Turn off the browser for {lastOrigin.current}?
          </DialogTitle>
          <DialogDescription>
            Everyone using a browser on this page will lose it immediately. You
            can't undo this.
          </DialogDescription>
          {turnOff.isError && (
            <p role="alert" className="text-sm text-destructive-text">
              {embedError(turnOff.error)}
            </p>
          )}
          <DialogFooter>
            <Button
              variant="secondary"
              disabled={turnOff.isPending}
              onClick={cancel}
            >
              Cancel
            </Button>
            <Button
              variant="destructive"
              disabled={turnOff.isPending}
              onClick={() => target && turnOff.mutate(target)}
            >
              Turn off
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}
