import { Outlet } from "react-router-dom";
import { CreatorDirectoryBoundary } from "@/components/CreatorDirectoryBoundary";
import { Status404 } from "@/components/Status404";
import { isNotFound, useEmployees } from "./employeesApi";
import { LoadError } from "./LoadError";

export function EmployeesLayout() {
  const { data, error, refetch } = useEmployees();
  return (
    <div className="container mx-auto">
      <main>
        {isNotFound(error) ? (
          <Status404 />
        ) : error && !data ? (
          <LoadError onRetry={refetch} />
        ) : (
          <CreatorDirectoryBoundary>
            <Outlet />
          </CreatorDirectoryBoundary>
        )}
      </main>
    </div>
  );
}
