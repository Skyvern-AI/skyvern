import { Button } from "@/components/ui/button";
import { EmployeeActivityLine } from "@/routes/employees/EmployeeActivityLine";
import { ResponsibilitiesBox } from "@/routes/employees/EmployeeFrame";
import { EmployeeHead } from "@/routes/employees/EmployeeHead";
import { EmployeeRoute } from "@/routes/employees/EmployeeRoute";
import { ResponsibilitiesText } from "@/routes/employees/ResponsibilitiesText";
import { toDraftLines } from "@/routes/employees/responsibilityLines";
import type { Employee } from "@/routes/employees/types";
import { GearIcon } from "@radix-ui/react-icons";
import { Link } from "react-router-dom";

export function EmployeePage() {
  return <EmployeeRoute Page={Overview} />;
}

type Props = { employee: Employee };

function Overview({ employee }: Props) {
  const employeeId = employee.employee_id;
  return (
    <>
      <Button
        asChild
        variant="outline"
        className="gap-2 max-md:h-11 max-md:self-end md:absolute md:right-0 md:top-8"
      >
        <Link to={`/employees/${employeeId}/settings`}>
          <GearIcon className="size-4" />
          Settings
        </Link>
      </Button>
      <EmployeeHead employee={employee} />
      <div className="mt-4 max-w-full">
        <EmployeeActivityLine activity={employee.activity} />
      </div>
      <ResponsibilitiesBox>
        <ResponsibilitiesText
          to={`/employees/${employeeId}/responsibilities`}
          name={employee.name}
          lines={toDraftLines(employee.responsibilities.lines)}
        />
      </ResponsibilitiesBox>
    </>
  );
}
