import { useQuery } from "@tanstack/react-query";
import { getClient } from "@/api/AxiosClient";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";

export type GmailLabelChoice = { value: string; name: string };

type Options = {
  credentialId: string;
  enabled: boolean;
};

export function useGmailLabels({ credentialId, enabled }: Options) {
  const credentialGetter = useCredentialGetter();

  return useQuery<GmailLabelChoice[]>({
    queryKey: ["gmailLabels", credentialId],
    queryFn: async () => {
      const client = await getClient(credentialGetter);
      const { data } = await client.get<{ labels: GmailLabelChoice[] }>(
        "/integrations/google/gmail/labels",
        { params: { credential_id: credentialId } },
      );
      return data.labels;
    },
    enabled: enabled && Boolean(credentialId),
    staleTime: 30_000,
    retry: false,
  });
}
