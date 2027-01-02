import { Link } from "react-router-dom";
import { useIsBelowMd } from "@/hooks/useIsBelowMd";
import { cn } from "@/util/utils";
import { EmployeeActivityLine } from "./EmployeeActivityLine";
import type { EmployeeRole } from "./gallery";
import { employeeStyle } from "./kindStyles";
import { Portrait } from "./Portrait";
import { ResponsibilitiesSheet } from "./ResponsibilitiesSheet";
import type { Employee } from "./types";

type Props = {
  employee: Employee;
  role: EmployeeRole | undefined;
};

export function TeamCard({ employee, role }: Props) {
  const isPhone = useIsBelowMd();
  const to =
    employee.status === "training"
      ? `/employees/train/${employee.employee_id}`
      : `/employees/${employee.employee_id}`;

  if (isPhone) return <PhoneTeamRow employee={employee} to={to} />;

  const style = employeeStyle(employee.picture_key, role?.kind);
  const duties = employee.responsibilities.lines
    .filter((line) => line.heading === "does")
    .map((line) => line.text);
  const points =
    role &&
    role.lines.every(
      (line) => line.heading !== "does" || duties.includes(line.text),
    )
      ? role.card
      : duties.slice(0, 3);

  return (
    <Link
      to={to}
      className="group flex flex-col overflow-hidden rounded-2xl border border-border/70 bg-slate-elevation1 text-foreground transition-[border-color,box-shadow,transform] hover:-translate-y-0.5 hover:border-foreground/20 hover:shadow-[0_12px_32px_rgba(0,0,0,0.08)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/40 motion-reduce:transition-none motion-reduce:hover:translate-y-0 dark:hover:shadow-[0_12px_32px_rgba(0,0,0,0.35)]"
    >
      <div className={cn("relative h-44 overflow-hidden", style.stage)}>
        <ResponsibilitiesSheet points={points} />
      </div>
      <div className="flex flex-1 flex-col gap-1.5 px-4 pb-4 pt-3.5">
        <span
          className={cn(
            "truncate text-[11px] font-semibold uppercase leading-4 tracking-wider",
            style.ink,
          )}
        >
          {employee.title}
        </span>
        <div className="flex min-w-0 items-center gap-2 text-[15px] font-semibold leading-[21px]">
          <Portrait
            pictureKey={employee.picture_key}
            name={employee.name}
            className="size-6"
          />
          <span className="min-w-0 [overflow-wrap:anywhere]">
            {employee.name}
          </span>
        </div>
        <EmployeeActivityLine activity={employee.activity} />
        {employee.summary ? (
          <span className="mt-0.5 truncate text-[12.5px] tabular-nums leading-[17px] text-muted-foreground">
            {employee.summary}
          </span>
        ) : null}
      </div>
    </Link>
  );
}

function PhoneTeamRow({ employee, to }: { employee: Employee; to: string }) {
  return (
    <Link
      to={to}
      className="flex gap-3 rounded-2xl border border-border/70 bg-slate-elevation1 p-3.5"
    >
      <Portrait
        pictureKey={employee.picture_key}
        name={employee.name}
        className="size-12"
      />
      <div className="min-w-0">
        <div className="text-base font-semibold leading-[22px] [overflow-wrap:anywhere]">
          {employee.name}
        </div>
        <div className="truncate text-sm leading-5 text-muted-foreground">
          {employee.title}
        </div>
        <EmployeeActivityLine activity={employee.activity} />
      </div>
    </Link>
  );
}
