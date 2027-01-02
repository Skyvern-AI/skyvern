import {
  useIsMutating,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { isAxiosError } from "axios";
import { getClient, putOnPageExit } from "@/api/AxiosClient";
import { isForbiddenError } from "@/api/forbidden";
import { toast } from "@/components/ui/use-toast";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { useFeatureFlag } from "@/hooks/useFeatureFlag";
import {
  getActiveOrgQueryKeyScope,
  getOrgScopedQueryKey,
  useActiveOrgId,
} from "@/store/ActiveOrgContext";
import { isCapabilityAllowed, usePageSlots } from "@/store/PageSlots";
import { AI_EMPLOYEES_FLAG } from "@/util/featureFlags";
import {
  type Employee,
  type EmployeeQuestion,
  type LineHeading,
  type TrainRequest,
} from "./types";
import { storeUnsaved } from "./unsavedResponsibilities";

export type EmployeesResponse = {
  employees: Employee[];
  questions: EmployeeQuestion[];
};

export type EmployeePatch = Partial<
  Pick<
    Employee,
    | "name"
    | "title"
    | "picture_key"
    | "monthly_budget_credits"
    | "reminder_minutes"
    | "cancel_minutes"
    | "time_zone"
    | "signature_says_ai"
  >
>;

export type ResponsibilitiesRequest = {
  lines: { id?: string; heading: LineHeading; text: string }[];
  expected_version: number;
};

export function useEmployeesAccess() {
  const { permissions } = usePageSlots();
  const flag = useFeatureFlag(AI_EMPLOYEES_FLAG);
  return {
    ready: permissions?.status !== "loading",
    enabled: flag === true && isCapabilityAllowed(permissions, "employee.read"),
    canTrain: isCapabilityAllowed(permissions, "employee.use"),
  };
}

export function isNotFound(error: unknown): boolean {
  return isAxiosError(error) && error.response?.status === 404;
}

export function employeeErrorMessage(error: unknown): string {
  if (isAxiosError<{ detail?: string | { message?: unknown } }>(error)) {
    const detail = error.response?.data?.detail;
    const message = typeof detail === "string" ? detail : detail?.message;
    if (typeof message === "string" && message.trim()) return message;
  }
  return "Something went wrong. Try again.";
}

export function showEmployeeError(
  error: unknown,
  title = "Couldn't save your changes",
) {
  toast({
    variant: "destructive",
    title,
    description: employeeErrorMessage(error),
  });
}

export function conflictingEmployee(error: unknown): Employee | null {
  if (
    isAxiosError<{ detail?: { employee?: Employee } }>(error) &&
    error.response?.status === 409
  ) {
    return error.response.data?.detail?.employee ?? null;
  }
  return null;
}

function useEmployeesKey() {
  const scope = getActiveOrgQueryKeyScope(useActiveOrgId());
  return (...parts: unknown[]) =>
    getOrgScopedQueryKey(["employees", ...parts], scope);
}

function employeePath(employeeId: string) {
  return `/employees/${encodeURIComponent(employeeId)}`;
}

export function useEmployees() {
  const credentialGetter = useCredentialGetter();
  const key = useEmployeesKey();
  return useQuery({
    queryKey: key("list"),
    queryFn: async () => {
      const client = await getClient(credentialGetter, "sans-api-v1");
      return (await client.get<EmployeesResponse>("/employees")).data;
    },
    staleTime: 0,
    refetchInterval: (query) =>
      isNotFound(query.state.error) || isForbiddenError(query.state.error)
        ? false
        : 30_000,
  });
}

export function useEmployee(employeeId: string) {
  const credentialGetter = useCredentialGetter();
  const key = useEmployeesKey();
  const queryClient = useQueryClient();
  return useQuery({
    queryKey: key("one", employeeId),
    queryFn: async () => {
      const client = await getClient(credentialGetter, "sans-api-v1");
      return (await client.get<Employee>(employeePath(employeeId))).data;
    },
    staleTime: 0,
    initialData: () =>
      queryClient
        .getQueryData<EmployeesResponse>(key("list"))
        ?.employees.find((employee) => employee.employee_id === employeeId),
  });
}

// For a change whose answer got lost or came late: the server knows better.
export function useReadEmployeeAgain(employeeId: string) {
  const queryClient = useQueryClient();
  const queryKey = useEmployeesKey()("one", employeeId);
  return () => void queryClient.invalidateQueries({ queryKey });
}

function mutationScope(employeeId: string) {
  return "employee-" + employeeId;
}

// Also true for a save that goes on after somebody has left the page.
export function useIsSaving(employeeId: string): boolean {
  const id = mutationScope(employeeId);
  return (
    useIsMutating({ predicate: ({ options }) => options.scope?.id === id }) > 0
  );
}

function useEmployeeMutationOptions(employeeId?: string) {
  const queryClient = useQueryClient();
  const key = useEmployeesKey();
  const listKey = key("list");

  async function cancelReads(id: string) {
    await Promise.all([
      queryClient.cancelQueries({ queryKey: listKey, exact: true }),
      queryClient.cancelQueries({ queryKey: key("one", id), exact: true }),
    ]);
  }

  async function store(employee: Employee) {
    const id = employee.employee_id;
    await cancelReads(id);
    queryClient.setQueryData(key("one", id), employee);
    queryClient.setQueryData<EmployeesResponse>(listKey, (list) => {
      if (!list) return;
      const employees = [...list.employees];
      const index = employees.findIndex((item) => item.employee_id === id);
      if (employee.status === "archived") {
        if (index !== -1) employees.splice(index, 1);
      } else if (index === -1) employees.push(employee);
      else employees[index] = employee;
      return { ...list, employees };
    });
  }

  return {
    scope: employeeId ? { id: mutationScope(employeeId) } : undefined,
    onMutate: employeeId ? () => cancelReads(employeeId) : undefined,
    onSettled: async (answer: Employee | undefined, error: unknown) => {
      const employee = answer ?? conflictingEmployee(error);
      if (employee) await store(employee);
      // The server may have changed it all the same, so nobody starts from the old one.
      else if (employeeId)
        queryClient.removeQueries({
          queryKey: key("one", employeeId),
          exact: true,
          type: "inactive",
        });
      void queryClient.invalidateQueries({ queryKey: listKey });
    },
  };
}

export function useTrainEmployee() {
  const credentialGetter = useCredentialGetter();
  return useMutation<Employee, Error, TrainRequest>({
    ...useEmployeeMutationOptions(),
    mutationFn: async (request) => {
      const client = await getClient(credentialGetter, "sans-api-v1");
      return (await client.post<Employee>("/employees", request)).data;
    },
  });
}

export function useUpdateEmployee(employeeId: string) {
  const credentialGetter = useCredentialGetter();
  return useMutation<Employee, Error, EmployeePatch>({
    ...useEmployeeMutationOptions(employeeId),
    mutationFn: async (patch) => {
      const client = await getClient(credentialGetter, "sans-api-v1");
      return (await client.patch<Employee>(employeePath(employeeId), patch))
        .data;
    },
    onSuccess: ({ status }) => {
      if (status !== "training") toast({ title: "Saved" });
    },
    onError: useReadEmployeeAgain(employeeId),
  });
}

export type PutLines = (request: ResponsibilitiesRequest) => Promise<Employee>;

// One mutation sends all requests of a save, so a start or the save of a page
// that was opened again waits for the last one.
export function useSaveResponsibilities(employeeId: string) {
  const credentialGetter = useCredentialGetter();
  const mutationKey = useEmployeesKey()("responsibilities", employeeId);
  const saving = useIsMutating({ mutationKey }) > 0;
  const { onSettled, ...options } = useEmployeeMutationOptions(employeeId);
  const { mutateAsync } = useMutation<
    boolean,
    Error,
    (put: PutLines) => Promise<boolean>
  >({
    ...options,
    mutationKey,
    mutationFn: (save) =>
      save(async (request) => {
        try {
          const client = await getClient(credentialGetter, "sans-api-v1");
          const { data } = await client.put<Employee>(
            `${employeePath(employeeId)}/responsibilities`,
            request,
          );
          await onSettled(data, null);
          return data;
        } catch (error) {
          await onSettled(undefined, error);
          throw error;
        }
      }),
  });
  return { mutateAsync, saving };
}

export function useStartEmployee(employeeId: string) {
  const credentialGetter = useCredentialGetter();
  return useMutation<Employee, Error, void>({
    ...useEmployeeMutationOptions(employeeId),
    mutationFn: async () => {
      const client = await getClient(credentialGetter, "sans-api-v1");
      return (await client.post<Employee>(`${employeePath(employeeId)}/start`))
        .data;
    },
  });
}

export function useArchiveEmployee(employee: Employee) {
  const credentialGetter = useCredentialGetter();
  const employeeId = employee.employee_id;
  const readAgain = useReadEmployeeAgain(employeeId);
  return useMutation<Employee, Error, void>({
    ...useEmployeeMutationOptions(employeeId),
    mutationFn: async () => {
      const client = await getClient(credentialGetter, "sans-api-v1");
      const { data } = await client.post<Employee>(
        `${employeePath(employeeId)}/archive`,
      );
      storeUnsaved(employeeId, null);
      return data;
    },
    onError: (error) => {
      showEmployeeError(error, `Couldn't remove ${employee.name}`);
      readAgain();
    },
  });
}

export function saveResponsibilitiesOnPageExit(
  employeeId: string,
  request: ResponsibilitiesRequest,
): void {
  void putOnPageExit(`${employeePath(employeeId)}/responsibilities`, request);
}
