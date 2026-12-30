import { useQuery } from "@tanstack/react-query";
import { getClient } from "@/api/AxiosClient";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { useHasCapability } from "@/store/PageSlots";

const POLL_INTERVAL_MS = 15_000;

export type VerificationRequest = {
  workflow_run_id: string;
  workflow_title: string;
  verification_code_polling_started_at: string;
};

/** The runs that wait right now for a code that this person has to type: another member's are left out. */
export function useVerificationRequests(): VerificationRequest[] {
  const credentialGetter = useCredentialGetter();
  const canReadRuns = useHasCapability("workflow_run.read");
  const { data } = useQuery({
    queryKey: ["verificationRequests"],
    queryFn: async () => {
      const client = await getClient(credentialGetter, "sans-api-v1");
      const response = await client.get<VerificationRequest[]>(
        "/credentials/totp/requests",
      );
      return response.data;
    },
    enabled: canReadRuns,
    refetchInterval: POLL_INTERVAL_MS,
    // required for OS-level notifications to work
    refetchIntervalInBackground: true,
    refetchOnWindowFocus: "always",
  });
  return data ?? [];
}
