import { BackToEmployee, ReadOnlyNote } from "@/routes/employees/EmployeeFrame";
import { EmployeeHead } from "@/routes/employees/EmployeeHead";
import { EmployeeRoute } from "@/routes/employees/EmployeeRoute";
import { SignatureCard } from "@/routes/employees/EmployeeSettingsCards";
import { RemoveEmployee } from "@/routes/employees/RemoveEmployee";
import type { Employee } from "@/routes/employees/types";

export function EmployeeSettingsPage() {
  return <EmployeeRoute Page={Settings} plain />;
}

type Props = { employee: Employee };

function Settings({ employee }: Props) {
  return (
    <>
      <BackToEmployee employee={employee} />
      <EmployeeHead employee={employee} editable={employee.can_change} />
      <div className="mt-7 w-full max-w-[40rem]">
        <SignatureCard employee={employee} />
      </div>
      {employee.can_change ? (
        <RemoveEmployee employee={employee} />
      ) : (
        <ReadOnlyNote name={employee.name} />
      )}
    </>
  );
}
