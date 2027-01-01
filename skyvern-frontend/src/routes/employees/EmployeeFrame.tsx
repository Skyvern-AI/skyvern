import background from "@/assets/promptBoxBg.png";
import { Status404 } from "@/components/Status404";
import { Skeleton } from "@/components/ui/skeleton";
import { isNotFound } from "@/routes/employees/employeesApi";
import { LoadError } from "@/routes/employees/LoadError";
import { cn } from "@/util/utils";
import { ArrowLeftIcon } from "@radix-ui/react-icons";
import type { ReactNode } from "react";
import { Link } from "react-router-dom";

type Props = {
  training?: boolean;
  editable?: boolean;
  children: ReactNode;
};

export function EmployeeFrame({ training, editable, children }: Props) {
  return (
    <div
      className={cn(
        "relative isolate flex flex-col items-center pt-12 max-md:items-stretch max-md:pt-0",
        editable && "max-md:pb-[calc(7rem+env(safe-area-inset-bottom))]",
      )}
    >
      <div
        aria-hidden="true"
        className="pointer-events-none absolute inset-x-0 top-0 -z-10 h-[30rem] opacity-85 invert [mask-image:radial-gradient(closest-side,#000_35%,transparent_100%)] dark:opacity-100 dark:invert-0 md:h-[35rem]"
        style={{ background: `url(${background}) 50% / cover no-repeat` }}
      />
      {training && (
        <div className="flex h-12 items-center md:hidden">
          <Link
            to="/employees"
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

export function EmployeeLoading({
  error,
  onRetry,
}: {
  error: unknown;
  onRetry: () => void;
}) {
  if (isNotFound(error)) return <Status404 />;
  if (error) return <LoadError onRetry={onRetry} />;
  return (
    <>
      <Skeleton className="size-[88px] rounded-full max-md:size-[72px]" />
      <Skeleton className="mt-3 h-9 w-40" />
      <Skeleton className="mt-7 h-80 w-full max-w-[45rem] rounded-2xl" />
    </>
  );
}

export function ResponsibilitiesBox({
  editable,
  children,
}: Omit<Props, "training">) {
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
