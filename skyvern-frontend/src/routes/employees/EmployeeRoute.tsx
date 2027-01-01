import {
  EmployeeFrame,
  EmployeeLoading,
} from "@/routes/employees/EmployeeFrame";
import { isNotFound, useEmployee } from "@/routes/employees/employeesApi";
import type { Employee } from "@/routes/employees/types";
import type { ComponentType } from "react";
import { Navigate, useParams } from "react-router-dom";

type Props = {
  Page: ComponentType<{ employee: Employee }>;
  fullScreen?: boolean;
  plain?: boolean;
};

export function EmployeeRoute({ Page, fullScreen, plain }: Props) {
  const { employeeId } = useParams();
  const { data, error, refetch } = useEmployee(employeeId!);
  const employee = isNotFound(error) ? undefined : data;
  if (employee?.status === "archived")
    return <Navigate to="/employees" replace />;
  if (employee?.status === "training") {
    return <Navigate to={`/employees/train/${employee.employee_id}`} replace />;
  }
  return (
    <EmployeeFrame
      back={fullScreen ? `/employees/${employeeId}` : undefined}
      editable={fullScreen && employee?.can_change}
      plain={plain}
    >
      {employee ? (
        <Page key={employee.employee_id} employee={employee} />
      ) : (
        <EmployeeLoading error={error} onRetry={refetch} plain={plain} />
      )}
    </EmployeeFrame>
  );
}
