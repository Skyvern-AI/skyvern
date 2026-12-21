import { useRef, useState } from "react";
import { flushSync } from "react-dom";
import {
  EyeClosedIcon,
  EyeOpenIcon,
  PlusIcon,
  TrashIcon,
} from "@radix-ui/react-icons";

import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import {
  matchesBase,
  type SavedConfig,
  useWebhookHeaders,
} from "@/hooks/useWebhookHeaders";
import { useHasCapability } from "@/store/PageSlots";
import { cn } from "@/util/utils";

const maxRows = 10;
const mask = "**** **** **** ****";
const addressNotice =
  "To add an address, type every header value again. A saved value stays with its saved addresses.";

type HeaderRow = {
  id: number;
  name: string;
  savedName?: string;
  value: string;
  visible?: boolean;
};

type Draft = {
  base: SavedConfig;
  origins: { id: number; address: string }[];
  headers: HeaderRow[];
};

function toDraft(base: SavedConfig, canUpdate: boolean): Draft {
  if (canUpdate && !base.names.length) {
    return {
      base,
      origins: [{ id: 0, address: "" }],
      headers: [{ id: 0, name: "", value: "" }],
    };
  }
  return {
    base,
    origins: base.origins.map((address, id) => ({ id, address })),
    headers: base.names.map((name, id) => ({
      id,
      name,
      savedName: name,
      value: "",
    })),
  };
}

function matchesSaved({ origins, headers }: Draft, saved: SavedConfig) {
  if (!saved.names.length) {
    return (
      origins.length === 1 &&
      origins[0]?.address === "" &&
      headers.length === 1 &&
      headers[0]?.name === "" &&
      headers[0]?.value === ""
    );
  }
  return (
    origins.length === saved.origins.length &&
    origins.every(({ address }, i) => address === saved.origins[i]) &&
    headers.length === saved.names.length &&
    headers.every(
      ({ name, savedName, value }, i) =>
        !value && name === savedName && name === saved.names[i],
    )
  );
}

function isComplete({ origins, headers, base }: Draft) {
  if (!headers.length) return base.isUnreadable || base.names.length > 0;
  return (
    origins.every(({ address }) => address) &&
    headers.every(
      ({ name, savedName, value }) => name && (name === savedName || value),
    )
  );
}

function normalizedOrigin(address: string) {
  if (!/^https?:\/\/[^/?#@\\\s]+\/?$/i.test(address)) return null;
  try {
    return new URL(address).origin;
  } catch {
    return null;
  }
}

function validationMessage({ origins, headers, base }: Draft) {
  if (!headers.length) return null;
  const addresses = origins.map(({ address }) => normalizedOrigin(address));
  if (!addresses.length) return "Add an address for these headers.";
  if (addresses.some((address, index) => !address && origins[index]?.address)) {
    return "Enter an address such as https://gateway.example.com, without a path.";
  }
  const names = headers.map(({ name }) => name.toLowerCase()).filter(Boolean);
  if (new Set(names).size !== names.length) {
    return "Use a different name for each header.";
  }
  if (headers.some(({ value }) => value === "***")) {
    return "You can't use *** as a header value.";
  }
  if (
    addresses.some((address) => address && !base.origins.includes(address)) &&
    headers.some(({ savedName, value }) => savedName && !value)
  ) {
    return addressNotice;
  }
  return null;
}

function removalMessage({ base, headers }: Draft) {
  const removed = base.names.filter(
    (name) => !headers.some((row) => row.name === name),
  );
  if (!removed.length) return null;
  if (removed.length === 1) {
    return `Save removes the header ${removed[0]}. Skyvern then stops sending it.`;
  }
  const names = `${removed.slice(0, -1).join(", ")} and ${removed[removed.length - 1]}`;
  return `Save removes the headers ${names}. Skyvern then stops sending them.`;
}

function WebhookHeadersCard() {
  const { data, isLoading, isUnreadable, isSaving, save } = useWebhookHeaders();
  const canUpdate = useHasCapability("organization.settings.update");
  const [draft, setDraft] = useState<Draft | null>(null);
  const nextId = useRef(maxRows);
  const saved = {
    origins: data?.origins ?? [],
    names: Object.keys(data?.headers ?? {}),
    isUnreadable,
  };
  const form = canUpdate && draft ? draft : toDraft(saved, canUpdate);
  const { origins, headers } = form;
  const outOfDate =
    draft && !matchesBase(draft.base, isUnreadable ? null : data);
  const showConflict = canUpdate && outOfDate && !isSaving;
  const currentDraft = canUpdate && !outOfDate ? draft : null;
  const message = currentDraft && validationMessage(currentDraft);
  const needsValues = message === addressNotice;
  const removal = currentDraft && removalMessage(currentDraft);
  const canSave =
    currentDraft && !isSaving && !message && isComplete(currentDraft);

  function updateDraft(changes: Partial<Omit<Draft, "base">>) {
    const next = { ...form, ...changes };
    const unchanged =
      matchesSaved(next, next.base) || (outOfDate && matchesSaved(next, saved));
    setDraft(unchanged ? null : next);
  }

  function saveHeaders() {
    if (!canSave || !currentDraft) return;
    save(
      {
        origins: headers.length ? origins.map((row) => row.address) : [],
        headers: Object.fromEntries(
          headers.map(({ name, value }) => [name, value || "***"]),
        ),
      },
      currentDraft.base,
      // Clear the old draft before React Query notifies subscribers that saving ended.
      () => flushSync(() => setDraft(null)),
    );
  }

  function headerDescription() {
    if (!canUpdate) return "Saved values stay hidden.";
    if (needsValues) return addressNotice;
    if (form.base.names.length) {
      return "A saved value stays hidden. Type a new value to replace it.";
    }
    return "Skyvern sends them with every webhook to an allowed address. A saved value stays hidden.";
  }

  function renderHeader(row: HeaderRow, index: number) {
    const { id, name, savedName, value, visible } = row;
    const number = index + 1;
    const canKeepValue = name === savedName;
    let placeholder = canKeepValue ? mask : "Bearer ...";
    if (needsValues && savedName && !value)
      placeholder = "Type the value again";
    const EyeIcon = visible ? EyeClosedIcon : EyeOpenIcon;

    function updateHeader(changes: Partial<HeaderRow>) {
      updateDraft({
        headers: headers.map((header) =>
          header.id === id ? { ...header, ...changes } : header,
        ),
      });
    }

    return (
      <div
        key={id}
        className={cn(
          "flex flex-col gap-2 md:flex-row md:items-start",
          canUpdate && "max-md:grid max-md:grid-cols-[minmax(0,1fr)_auto]",
        )}
      >
        <Input
          id={`webhook-header-${number}`}
          aria-label={`Header name ${number}`}
          className="min-w-0 md:w-1/3"
          placeholder="Authorization"
          value={name}
          required
          readOnly={!canUpdate}
          disabled={isSaving}
          onChange={(event) => updateHeader({ name: event.target.value })}
        />
        <div className="relative min-w-0 md:flex-1">
          <Input
            aria-label={`Header value ${number}`}
            className="ph-no-capture pr-11 max-md:pr-12"
            type={!canUpdate || visible ? "text" : "password"}
            autoComplete="new-password"
            placeholder={placeholder}
            value={canUpdate ? value : mask}
            required={!canKeepValue}
            readOnly={!canUpdate}
            disabled={isSaving}
            onChange={(event) =>
              updateHeader({
                value: event.target.value,
                visible: !!event.target.value && visible,
              })
            }
          />
          {canUpdate && value && (
            <div className="absolute inset-y-0 right-1 flex items-center">
              <Button
                type="button"
                variant="secondary"
                size="sm"
                className="h-7 px-2 max-md:h-10 max-md:w-10"
                aria-label={`${visible ? "Hide" : "Show"} header value ${number}`}
                disabled={isSaving}
                onClick={() => updateHeader({ visible: !visible })}
              >
                <EyeIcon className="h-4 w-4" />
              </Button>
            </div>
          )}
        </div>
        {canUpdate && (
          <Button
            type="button"
            variant="secondary"
            size="icon"
            className="shrink-0 max-md:col-start-2 max-md:row-start-1 max-md:h-11 max-md:w-11"
            aria-label={`Remove header ${number}`}
            disabled={isSaving}
            onClick={() =>
              updateDraft({
                headers: headers.filter((row) => row.id !== id),
              })
            }
          >
            <TrashIcon className="h-4 w-4" />
          </Button>
        )}
      </div>
    );
  }

  return (
    <Card>
      <CardHeader className="border-b-2">
        <CardTitle className="text-lg">Webhook Headers</CardTitle>
        <CardDescription>
          Add your own headers to Skyvern's webhooks so that your API gateway
          can authenticate them.
        </CardDescription>
      </CardHeader>
      <CardContent className="ph-no-capture p-8 max-md:p-4 max-md:[&_input]:h-11">
        {isLoading ? (
          <Skeleton className="h-24 w-full" />
        ) : isUnreadable && !canUpdate ? (
          <p role="alert" className="text-sm text-destructive">
            Skyvern cannot read the saved webhook headers. Ask an organization
            admin to save them again.
          </p>
        ) : !data && !isUnreadable ? (
          <p role="alert" className="text-sm text-destructive">
            Couldn't load webhook headers. Refresh the page to try again.
          </p>
        ) : (
          <form
            className="space-y-5"
            onSubmit={(event) => {
              event.preventDefault();
              saveHeaders();
            }}
          >
            {isUnreadable && (
              <p role="alert" className="text-sm text-destructive">
                Skyvern cannot read the saved headers, so webhook deliveries
                fail. Enter them again.
              </p>
            )}
            {!canUpdate && (
              <p className="text-sm text-muted-foreground">
                Only an organization admin can change webhook headers.
              </p>
            )}
            {!canUpdate && !headers.length ? (
              <p className="text-sm text-muted-foreground">
                No webhook headers are set.
              </p>
            ) : (
              <>
                <section className="space-y-2">
                  <Label htmlFor="webhook-address-1">Allowed Addresses</Label>
                  <p className="text-[0.8rem] text-muted-foreground max-md:text-[13px]">
                    Skyvern adds the headers only to webhooks sent to these
                    addresses, on any path.
                  </p>
                  {origins.map(({ id, address }, index) => (
                    <div key={id} className="flex items-center gap-2">
                      <Input
                        id={`webhook-address-${index + 1}`}
                        aria-label={`Address ${index + 1}`}
                        className="min-w-0 flex-1"
                        placeholder="https://gateway.example.com"
                        value={address}
                        required={headers.length > 0}
                        readOnly={!canUpdate}
                        disabled={isSaving}
                        onChange={(event) =>
                          updateDraft({
                            origins: origins.map((row) =>
                              row.id === id
                                ? { id, address: event.target.value }
                                : row,
                            ),
                          })
                        }
                      />
                      {canUpdate && (
                        <Button
                          type="button"
                          variant="secondary"
                          size="icon"
                          className="shrink-0 max-md:h-11 max-md:w-11"
                          aria-label={`Remove address ${index + 1}`}
                          disabled={isSaving}
                          onClick={() =>
                            updateDraft({
                              origins:
                                origins.length === 1
                                  ? [{ id, address: "" }]
                                  : origins.filter((row) => row.id !== id),
                            })
                          }
                        >
                          <TrashIcon className="h-4 w-4" />
                        </Button>
                      )}
                    </div>
                  ))}
                  {canUpdate && (
                    <Button
                      type="button"
                      variant="secondary"
                      size="sm"
                      className="max-md:h-11 max-md:text-[13px]"
                      disabled={isSaving || origins.length >= maxRows}
                      onClick={() =>
                        updateDraft({
                          origins: [
                            ...origins,
                            { id: nextId.current++, address: "" },
                          ],
                        })
                      }
                    >
                      <PlusIcon className="mr-2 h-4 w-4" />
                      Add address
                    </Button>
                  )}
                </section>
                <section className="space-y-2">
                  <Label htmlFor="webhook-header-1">Headers</Label>
                  <p
                    role={needsValues ? "status" : undefined}
                    className="text-[0.8rem] text-muted-foreground max-md:text-[13px]"
                  >
                    {headerDescription()}
                  </p>
                  <div className="space-y-2 max-md:space-y-5">
                    {headers.map(renderHeader)}
                  </div>
                  {canUpdate && (
                    <Button
                      type="button"
                      variant="secondary"
                      size="sm"
                      className="max-md:h-11 max-md:text-[13px]"
                      disabled={isSaving || headers.length >= maxRows}
                      onClick={() =>
                        updateDraft({
                          headers: [
                            ...headers,
                            { id: nextId.current++, name: "", value: "" },
                          ],
                        })
                      }
                    >
                      <PlusIcon className="mr-2 h-4 w-4" />
                      Add header
                    </Button>
                  )}
                </section>
              </>
            )}
            {showConflict && (
              <p role="alert" className="text-sm text-destructive">
                The saved headers changed while you edited. Discard your changes
                to see them.
              </p>
            )}
            {message && !needsValues && (
              <p role="alert" className="text-sm text-destructive">
                {message}
              </p>
            )}
            {removal && (
              <p
                role="status"
                className="text-sm text-muted-foreground [overflow-wrap:anywhere]"
              >
                {removal}
              </p>
            )}
            {canUpdate && (
              <div className="flex flex-wrap items-center gap-3 max-md:flex-col max-md:items-stretch max-md:[&_button]:h-11 max-md:[&_button]:w-full">
                <Button type="submit" disabled={!canSave}>
                  {isSaving ? "Saving..." : "Save"}
                </Button>
                {showConflict && (
                  <Button
                    type="button"
                    variant="outline"
                    onClick={() => setDraft(null)}
                  >
                    Discard changes
                  </Button>
                )}
              </div>
            )}
          </form>
        )}
      </CardContent>
    </Card>
  );
}

export { WebhookHeadersCard };
