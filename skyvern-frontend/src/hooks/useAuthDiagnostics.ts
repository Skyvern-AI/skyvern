import { useQuery } from "@tanstack/react-query";
import axios from "axios";

import {
  getClient,
  isLocalOnlyRefusal,
  type CredentialGetter,
} from "@/api/AxiosClient";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";

export type AuthStatusValue =
  | "missing_api_key"
  | "invalid_format"
  | "invalid"
  | "expired"
  | "not_found"
  | "ok";

export type AuthDiagnosticsResponse = {
  status: AuthStatusValue;
  detail?: string;
  next_step?: string;
};

async function fetchDiagnostics(
  credentialGetter: CredentialGetter | null,
): Promise<AuthDiagnosticsResponse> {
  const client = await getClient(credentialGetter);
  try {
    const response = await client.get<AuthDiagnosticsResponse>(
      "/internal/auth/status",
    );
    return response.data;
  } catch (error) {
    if (
      isLocalOnlyRefusal(error) ||
      (axios.isAxiosError(error) && error.response?.status === 404)
    ) {
      return { status: "ok" };
    }
    throw error;
  }
}

function useAuthDiagnostics() {
  const credentialGetter = useCredentialGetter();
  return useQuery<AuthDiagnosticsResponse, Error>({
    queryKey: ["internal", "auth", "status"],
    queryFn: () => fetchDiagnostics(credentialGetter),
    retry: false,
    refetchOnWindowFocus: false,
  });
}

export { useAuthDiagnostics };
