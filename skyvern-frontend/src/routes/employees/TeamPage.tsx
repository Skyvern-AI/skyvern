import { PlusIcon } from "@radix-ui/react-icons";
import { Link, Navigate } from "react-router-dom";
import { UsersIcon } from "@/components/icons/UsersIcon";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { useEmployees, useEmployeesAccess } from "./employeesApi";
import { TeamCard } from "./TeamCard";
import { useGallery } from "./useGallery";

export function TeamPage() {
  const { data } = useEmployees();
  const { canTrain } = useEmployeesAccess();
  const gallery = useGallery();

  if (data?.employees.length === 0) {
    return <Navigate to="/employees/train" replace />;
  }

  return (
    <>
      <div className="flex flex-wrap items-center justify-between gap-4 max-md:flex-nowrap">
        <div className="flex items-center gap-2">
          <UsersIcon className="size-6 max-md:hidden" />
          <h1 className="text-2xl max-md:font-semibold">Employees</h1>
        </div>
        {canTrain ? (
          <Button asChild variant="outline" className="gap-2 max-md:h-11">
            <Link to="/employees/train">
              <PlusIcon className="size-4" />
              <span className="max-md:hidden">Train an AI employee</span>
              <span className="md:hidden">Train</span>
            </Link>
          </Button>
        ) : null}
      </div>
      <h2 className="mb-3 mt-9 text-lg font-semibold leading-7 max-md:mt-6 max-md:text-base max-md:leading-[22px]">
        Your team
      </h2>
      <div className="grid grid-cols-1 gap-2.5 md:grid-cols-2 md:gap-4 lg:grid-cols-3">
        {data && !gallery.isPending
          ? data.employees.map((employee) => (
              <TeamCard
                key={employee.employee_id}
                employee={employee}
                role={gallery.data?.roleById(employee.role_id)}
              />
            ))
          : [0, 1, 2].map((index) => (
              <Skeleton
                key={index}
                className="h-[91px] rounded-2xl md:h-[279px]"
              />
            ))}
      </div>
    </>
  );
}
