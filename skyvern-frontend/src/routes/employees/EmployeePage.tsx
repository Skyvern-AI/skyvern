import { EmployeeActivityLine } from "@/routes/employees/EmployeeActivityLine";
import {
  EmployeeFrame,
  EmployeeLoading,
  ResponsibilitiesBox,
} from "@/routes/employees/EmployeeFrame";
import { EmployeeHead } from "@/routes/employees/EmployeeHead";
import { isNotFound, useEmployee } from "@/routes/employees/employeesApi";
import { ResponsibilitiesText } from "@/routes/employees/ResponsibilitiesText";
import { toDraftLines } from "@/routes/employees/responsibilityLines";
import { readUnsaved } from "@/routes/employees/unsavedResponsibilities";
import { Navigate, useParams } from "react-router-dom";

export function EmployeePage() {
  const { employeeId } = useParams();
  const { data, error, refetch } = useEmployee(employeeId!);
  const employee = isNotFound(error) ? undefined : data;
  if (employee?.status === "archived")
    return <Navigate to="/employees" replace />;
  if (
    employee?.status === "training" ||
    // What this person has left unsaved waits there.
    (employee?.can_change && readUnsaved(employee.employee_id))
  ) {
    return <Navigate to={`/employees/train/${employee.employee_id}`} replace />;
  }
  return (
    <EmployeeFrame>
      {employee ? (
        <>
          <EmployeeHead employee={employee} />
          <div className="mt-4 max-w-full">
            <EmployeeActivityLine activity={employee.activity} />
          </div>
          <ResponsibilitiesBox>
            <ResponsibilitiesText
              name={employee.name}
              lines={toDraftLines(employee.responsibilities.lines)}
            />
          </ResponsibilitiesBox>
        </>
      ) : (
        <EmployeeLoading error={error} onRetry={refetch} />
      )}
    </EmployeeFrame>
  );
}
