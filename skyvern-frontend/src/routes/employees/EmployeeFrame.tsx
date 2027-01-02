import background from "@/assets/promptBoxBg.png";
import { Status404 } from "@/components/Status404";
import { Skeleton } from "@/components/ui/skeleton";
import { isNotFound } from "@/routes/employees/employeesApi";
import { LoadError } from "@/routes/employees/LoadError";
import type { Employee } from "@/routes/employees/types";
import { cn } from "@/util/utils";
import { ArrowLeftIcon } from "@radix-ui/react-icons";
import type { ReactNode } from "react";
import { Link } from "react-router-dom";

type Props = {
  back?: string;
  editable?: boolean;
  plain?: boolean;
  children: ReactNode;
};

export function EmployeeFrame({ back, editable, plain, children }: Props) {
  return (
    <div
      className={cn(
        "relative isolate flex flex-col items-center pb-10 pt-12 max-md:items-stretch max-md:pb-8 max-md:pt-0 lg:pb-6",
        editable && "max-md:pb-[calc(7rem+env(safe-area-inset-bottom))]",
      )}
    >
      {!plain && (
        <div
          aria-hidden="true"
          className="pointer-events-none absolute inset-x-0 top-0 -z-10 h-[30rem] opacity-85 invert [mask-image:radial-gradient(closest-side,#000_35%,transparent_100%)] dark:opacity-100 dark:invert-0 md:h-[35rem]"
          style={{ background: `url(${background}) 50% / cover no-repeat` }}
        />
      )}
      {back && (
        <div className="flex h-12 items-center md:hidden">
          <Link
            to={back}
            aria-label="Back"
            className="-ml-3 flex size-11 items-center justify-center rounded-md"
          >
            <ArrowLeftIcon className="size-5" />
          </Link>
        </div>
      )}
      {children}
    </div>
  );
}

export function BackToEmployee({
  employee,
  className,
}: {
  employee: Employee;
  className?: string;
}) {
  return (
    <Link
      to={`/employees/${employee.employee_id}`}
      className={cn(
        "flex w-fit max-w-full items-center gap-1.5 text-sm text-muted-foreground hover:text-foreground max-md:min-h-12 md:absolute md:left-0 md:top-8 md:max-w-[calc(50%-4rem)]",
        className,
      )}
    >
      <ArrowLeftIcon aria-hidden className="size-4 shrink-0" />
      <span className="[overflow-wrap:anywhere]">Back to {employee.name}</span>
    </Link>
  );
}

export function BoxActions({ children }: { children: ReactNode }) {
  return (
    <div
      data-phone-action-bar
      className="flex items-center justify-end gap-4 border-t border-border p-3 max-md:fixed max-md:inset-x-0 max-md:bottom-[var(--phone-tab-bar-height,0px)] max-md:z-30 max-md:bg-background max-md:px-4 max-md:pb-[max(1.25rem,env(safe-area-inset-bottom))]"
    >
      {children}
    </div>
  );
}

export function ReadOnlyNote({ name }: { name: string }) {
  return (
    <p className="mt-[22px] text-center text-sm text-muted-foreground [overflow-wrap:anywhere] max-md:text-left">
      Only admins and the person who trained {name} can change this.
    </p>
  );
}

export function EmployeeLoading({
  error,
  onRetry,
  plain,
}: {
  error: unknown;
  onRetry: () => void;
  plain?: boolean;
}) {
  if (isNotFound(error)) return <Status404 />;
  if (error) return <LoadError onRetry={onRetry} />;
  return <EmployeeSkeleton plain={plain} />;
}

export function EmployeeSkeleton({ plain }: Pick<Props, "plain">) {
  return (
    <>
      <Skeleton className="size-[88px] rounded-full max-md:size-[72px]" />
      <Skeleton className="mt-3 h-9 w-40" />
      <Skeleton
        className={cn(
          "mt-7 h-80 w-full max-w-[45rem] rounded-2xl",
          plain && "max-w-[40rem] md:h-48",
        )}
      />
    </>
  );
}

export function ResponsibilitiesBox({
  editable,
  children,
}: Pick<Props, "editable" | "children">) {
  return (
    <div
      className={cn(
        "mt-7 flex w-full max-w-[45rem] flex-col rounded-2xl border border-input bg-background shadow-[0_12px_32px_rgba(0,0,0,0.06)] dark:bg-slate-elevation1 dark:shadow-[0_12px_32px_rgba(0,0,0,0.35)] max-md:mt-4",
        editable &&
          "transition-[border-color,box-shadow] focus-within:border-foreground/20 focus-within:shadow-[0_0_0_4px_rgba(79,70,229,0.10),0_12px_32px_rgba(0,0,0,0.06)] motion-reduce:transition-none dark:focus-within:shadow-[0_0_0_4px_rgba(165,180,252,0.14),0_12px_32px_rgba(0,0,0,0.35)]",
      )}
    >
      {children}
    </div>
  );
}
