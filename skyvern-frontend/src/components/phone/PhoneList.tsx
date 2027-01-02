import { CheckCircledIcon } from "@radix-ui/react-icons";
import {
  forwardRef,
  isValidElement,
  type ComponentProps,
  type HTMLAttributes,
  type ReactNode,
} from "react";
import { Link } from "react-router-dom";

import { Status } from "@/api/types";
import { RowActionsKebab, type RowActionItem } from "@/components/RowActions";
import { Checkbox } from "@/components/ui/checkbox";
import {
  iconForStatus,
  variantForStatus,
  statusFill,
} from "@/components/statusVisuals";
import { cn } from "@/util/utils";

import { phoneStatusLabel } from "./phoneStyles";

/** Phone-width replacement for a table: one card per row. */
function PhoneList({
  className,
  children,
}: {
  className?: string;
  children: ReactNode;
}) {
  return <ul className={cn("flex flex-col gap-2", className)}>{children}</ul>;
}

type PhoneCardSelection = {
  active: boolean;
  selected: boolean;
  onToggle: () => void;
  label: string;
};

function phoneSelectAction(onSelect: () => void): RowActionItem {
  return {
    kind: "item",
    label: "Select",
    icon: <CheckCircledIcon className="mr-2 size-4" />,
    onSelect,
  };
}

// Agent and run renderers share their actions with the desktop context menu.
// Insert Select only into the phone dropdown, before the destructive group.
function phoneSelectionMenu(menu: ReactNode, onSelect: () => void) {
  if (
    !isValidElement<ComponentProps<typeof RowActionsKebab>>(menu) ||
    menu.type !== RowActionsKebab
  )
    return menu;

  const items = [...menu.props.items];
  const destructive = items.findIndex(
    (item) => item.kind === "item" && item.destructive,
  );
  let index = destructive < 0 ? items.length : destructive;
  if (items[index - 1]?.kind === "separator") index--;
  items.splice(index, 0, phoneSelectAction(onSelect));
  return <RowActionsKebab {...menu.props} items={items} />;
}

type PhoneCardProps = Omit<HTMLAttributes<HTMLLIElement>, "title"> & {
  /** The whole card opens this path except for its interactive controls. */
  to?: string;
  onOpen?: () => void;
  /** A RowActionsKebab in trailing gets a Select item when this is set. */
  selection?: PhoneCardSelection;
  leading?: ReactNode;
  title: ReactNode;
  /** Lines under the title, top to bottom. */
  children?: ReactNode;
  trailing?: ReactNode;
  footer?: ReactNode;
  className?: string;
};

const stretched =
  "after:absolute after:inset-0 after:rounded-xl focus-visible:outline-none focus-visible:after:ring-1 focus-visible:after:ring-ring";

const PhoneCard = forwardRef<HTMLLIElement, PhoneCardProps>(function PhoneCard(
  {
    to,
    onOpen,
    selection,
    leading,
    title,
    children,
    trailing,
    footer,
    className,
    ...props
  },
  ref,
) {
  const selecting = selection?.active;
  const titleClass =
    "line-clamp-2 text-[15px] font-medium leading-5 text-foreground [overflow-wrap:anywhere]";
  return (
    <li
      ref={ref}
      className={cn(
        "relative rounded-xl border border-border bg-slate-elevation1 transition-colors",
        (to || onOpen || selecting) && "active:bg-slate-elevation3",
        selecting &&
          selection.selected &&
          "border-blue-400 bg-slate-elevation3",
        className,
      )}
      {...props}
    >
      <div className="grid grid-cols-[auto_minmax(0,1fr)_auto] gap-x-3 p-3">
        {selecting ? (
          <div className="col-start-1 row-span-2 row-start-1 grid size-10 place-items-center">
            <Checkbox
              checked={selection.selected}
              onCheckedChange={selection.onToggle}
              aria-label={selection.label}
              className="size-5 after:absolute after:inset-0 after:z-20 after:rounded-xl"
            />
          </div>
        ) : leading ? (
          <div className="col-start-1 row-span-2 row-start-1">{leading}</div>
        ) : null}
        <div className="col-start-2 row-start-1 min-w-0 self-start">
          {!selecting && to ? (
            <Link to={to} className={cn(titleClass, stretched)}>
              {title}
            </Link>
          ) : !selecting && onOpen ? (
            <button
              type="button"
              onClick={onOpen}
              className={cn(titleClass, stretched, "text-left")}
            >
              {title}
            </button>
          ) : (
            <div className={titleClass}>{title}</div>
          )}
        </div>
        {trailing && !selecting ? (
          <div className="relative z-10 col-start-3 row-start-1 -mr-1.5 flex shrink-0 items-start [&>button:not([role=switch])]:-mb-5 [&>button:not([role=switch])]:-mt-2 [&>button:not([role=switch])]:size-10">
            {selection
              ? phoneSelectionMenu(trailing, selection.onToggle)
              : trailing}
          </div>
        ) : null}
        {children ? (
          <div
            {...(selecting ? { inert: "" } : {})}
            className="col-span-2 col-start-2 row-start-2 mt-0.5 flex min-w-0 flex-col gap-1.5 text-[13px] leading-5 text-muted-foreground [&_a]:relative [&_a]:z-10 [&_button]:relative [&_button]:z-10"
          >
            {children}
          </div>
        ) : null}
      </div>
      {footer ? (
        <div
          {...(selecting ? { inert: "" } : {})}
          className="relative z-10 border-t border-border px-3 py-2.5"
        >
          {footer}
        </div>
      ) : null}
    </li>
  );
});

/** A run's status as a colored tile at the start of a card. */
function PhoneStatusIcon({ status }: { status: Status | "pending" }) {
  return (
    <span
      title={phoneStatusLabel(status)}
      className={cn(
        "flex size-9 items-center justify-center rounded-lg text-foreground",
        statusFill[variantForStatus(status)],
      )}
    >
      {iconForStatus(status, "size-[18px] shrink-0")}
    </span>
  );
}

/** A square icon tile at the start of a card. */
function PhoneCardIcon({
  className,
  children,
}: {
  className?: string;
  children: ReactNode;
}) {
  return (
    <span
      className={cn(
        "flex size-9 items-center justify-center rounded-lg bg-slate-elevation3 text-muted-foreground",
        className,
      )}
    >
      {children}
    </span>
  );
}

/** Dot-separated facts on one line; wraps when the line is full. */
function PhoneCardMeta({ children }: { children: ReactNode }) {
  return (
    <div className="flex flex-wrap items-center gap-x-1.5 gap-y-0.5 [&>*:not(:last-child)]:after:ml-1.5 [&>*:not(:last-child)]:after:text-muted-foreground/60 [&>*:not(:last-child)]:after:content-['·'] [&>*]:whitespace-nowrap">
      {children}
    </div>
  );
}

function PhoneListPanel({
  className,
  children,
}: {
  className?: string;
  children: ReactNode;
}) {
  return (
    <li
      className={cn(
        "rounded-xl border border-border bg-slate-elevation1 p-3 [overflow-wrap:anywhere]",
        className,
      )}
    >
      {children}
    </li>
  );
}

function PhoneListMessage({ children }: { children: ReactNode }) {
  return (
    <div className="rounded-xl border border-dashed border-border px-4 py-10 text-center text-sm text-muted-foreground">
      {children}
    </div>
  );
}

function PhoneListSkeleton({ rows = 5 }: { rows?: number }) {
  return (
    <div role="status">
      <span className="sr-only">Loading</span>
      <ul className="flex flex-col gap-2" aria-hidden>
        {Array.from({ length: rows }, (_, index) => (
          <li
            key={index}
            className="h-[68px] animate-pulse rounded-xl border border-border bg-slate-elevation1"
          />
        ))}
      </ul>
    </div>
  );
}

export {
  type PhoneCardSelection,
  PhoneStatusIcon,
  PhoneCard,
  PhoneCardIcon,
  PhoneCardMeta,
  PhoneList,
  PhoneListMessage,
  PhoneListPanel,
  PhoneListSkeleton,
};
