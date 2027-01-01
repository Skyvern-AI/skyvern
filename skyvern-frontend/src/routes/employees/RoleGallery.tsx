import { useState } from "react";
import { ChevronDownIcon } from "@radix-ui/react-icons";
import { Skeleton } from "@/components/ui/skeleton";
import { cn } from "@/util/utils";
import type { EmployeeRole } from "./gallery";
import { RoleCard } from "./RoleCard";
import { useGallery } from "./useGallery";

const COLLAPSED_COUNT = 6;
const VISIBLE_INDUSTRIES = 9;

type Props = {
  onUse: (role: EmployeeRole) => void;
  busy: boolean;
  busyRoleId: string | null;
};

export function RoleGallery({ onUse, busy, busyRoleId }: Props) {
  const { data, isPending } = useGallery();
  const [selected, setSelected] = useState(0);
  const [expanded, setExpanded] = useState(false);
  const [showAllIndustries, setShowAllIndustries] = useState(false);

  if (isPending) {
    return (
      <div className="mx-auto w-full max-w-[60rem] pb-8">
        <div className="flex gap-3 overflow-hidden md:grid md:grid-cols-2 md:gap-4 lg:grid-cols-3">
          <Skeleton className="h-80 w-64 shrink-0 rounded-2xl md:w-auto" />
          <Skeleton className="h-80 w-64 shrink-0 rounded-2xl md:w-auto" />
          <Skeleton className="h-80 w-64 shrink-0 rounded-2xl md:w-auto" />
        </div>
      </div>
    );
  }
  if (!data) return null;

  const { INDUSTRIES } = data;
  const industry = INDUSTRIES[selected]!;
  const collapsed = !showAllIndustries && selected < VISIBLE_INDUSTRIES;

  return (
    <section className="mx-auto w-full max-w-[60rem] pb-8">
      <div className="mb-3.5 flex items-start justify-between gap-3 md:items-end">
        <div className="flex flex-col gap-1">
          <h2 className="text-lg font-semibold leading-7 tracking-tight md:text-xl">
            Start from a role
          </h2>
          <p className="text-[13px] text-muted-foreground">
            Ready-made responsibilities you can use as they are or change.
          </p>
        </div>
        {industry.roles.length > COLLAPSED_COUNT ? (
          <button
            type="button"
            aria-expanded={expanded}
            onClick={() => setExpanded((value) => !value)}
            className="hidden h-9 shrink-0 items-center gap-1.5 rounded-lg px-2 text-[13px] font-medium tabular-nums text-foreground transition-colors hover:bg-muted md:flex"
          >
            <ChevronDownIcon
              aria-hidden="true"
              className={cn(
                "size-3.5 transition-transform motion-reduce:transition-none",
                {
                  "rotate-180": expanded,
                },
              )}
            />
            {expanded ? "Show fewer" : `See all ${industry.roles.length}`}
          </button>
        ) : null}
      </div>
      <div className="-mx-4 mb-3 flex scroll-px-4 gap-2 overflow-x-auto px-4 py-1 md:mx-0 md:flex-wrap md:px-0">
        {INDUSTRIES.map((option, index) => (
          <button
            key={option.id}
            type="button"
            aria-pressed={index === selected}
            onClick={() => {
              setSelected(index);
              setExpanded(false);
            }}
            className={cn(
              "h-10 shrink-0 whitespace-nowrap rounded-full border px-3.5 text-[13px] font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/40 md:h-9",
              index === selected
                ? "border-cta bg-cta text-cta-foreground"
                : "border-border/70 text-muted-foreground hover:bg-muted hover:text-foreground",
              { "md:hidden": collapsed && index >= VISIBLE_INDUSTRIES },
            )}
          >
            {option.label}
          </button>
        ))}
        {collapsed ? (
          <button
            type="button"
            onClick={() => setShowAllIndustries(true)}
            className="hidden h-9 shrink-0 items-center gap-1.5 rounded-lg px-2 text-[13px] font-medium text-muted-foreground transition-colors hover:bg-muted hover:text-foreground md:flex"
          >
            {INDUSTRIES.length - VISIBLE_INDUSTRIES} more
            <ChevronDownIcon aria-hidden="true" className="size-3.5" />
          </button>
        ) : null}
      </div>
      <div
        key={industry.id}
        className="-mx-4 -mt-2 flex snap-x snap-mandatory scroll-px-4 gap-3 overflow-x-auto px-4 pb-2 pt-2 md:mx-0 md:mt-0 md:grid md:grid-cols-2 md:gap-4 md:overflow-visible md:px-0 md:py-0 lg:grid-cols-3"
      >
        {industry.roles.map((role, index) => (
          <RoleCard
            key={role.id}
            role={role}
            onUse={onUse}
            busy={busy}
            pending={busyRoleId === role.id}
            className={cn("w-64 shrink-0 snap-start md:w-auto", {
              "md:hidden": !expanded && index >= COLLAPSED_COUNT,
            })}
          />
        ))}
      </div>
    </section>
  );
}
