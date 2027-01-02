import { ArrowRightIcon, ReloadIcon } from "@radix-ui/react-icons";
import { cn } from "@/util/utils";
import type { EmployeeRole } from "./gallery";
import { KIND_STYLES } from "./kindStyles";
import { ResponsibilitiesSheet } from "./ResponsibilitiesSheet";

type Props = {
  role: EmployeeRole;
  onUse: (role: EmployeeRole) => void;
  busy: boolean;
  pending: boolean;
  className: string;
};

export function RoleCard({ role, onUse, busy, pending, className }: Props) {
  const style = KIND_STYLES[role.kind];
  return (
    <button
      type="button"
      disabled={busy}
      onClick={() => onUse(role)}
      className={cn(
        "group flex flex-col overflow-hidden rounded-2xl border border-border/70 bg-slate-elevation1 text-left text-foreground transition-[border-color,box-shadow,transform] hover:-translate-y-0.5 hover:border-foreground/20 hover:shadow-[0_12px_32px_rgba(0,0,0,0.08)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/40 motion-reduce:transition-none motion-reduce:hover:translate-y-0 dark:hover:shadow-[0_12px_32px_rgba(0,0,0,0.35)]",
        className,
      )}
    >
      <span
        className={cn(
          "relative block h-[150px] overflow-hidden md:h-44",
          style.stage,
        )}
      >
        <ResponsibilitiesSheet points={role.card} />
      </span>
      <span className="flex flex-1 flex-col gap-1.5 px-4 pb-4 pt-3.5">
        <span
          className={cn(
            "block text-[11px] font-semibold uppercase leading-4 tracking-wider max-md:text-[13px]",
            style.ink,
          )}
        >
          {role.kind}
        </span>
        <span
          className="line-clamp-2 text-[15px] font-semibold leading-[21px]"
          title={role.name}
        >
          {role.name}
        </span>
        <span className="block text-[12.5px] leading-[17px] text-muted-foreground max-md:text-[13px]">
          {role.works_in}
        </span>
        <span className="mt-auto flex items-center gap-1.5 pt-2 text-[13px] font-medium">
          Use this role
          {pending ? (
            <ReloadIcon
              aria-hidden="true"
              className="size-3.5 animate-spin motion-reduce:animate-none"
            />
          ) : (
            <ArrowRightIcon
              aria-hidden="true"
              className="size-3.5 transition-transform group-hover:translate-x-0.5 motion-reduce:transition-none"
            />
          )}
        </span>
      </span>
    </button>
  );
}
