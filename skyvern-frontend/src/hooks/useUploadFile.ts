import { getClient } from "@/api/AxiosClient";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";

export const FILE_SIZE_LIMIT_IN_BYTES = 30 * 1024 * 1024; // 30 MB

export type UploadedFile = {
  s3uri: string;
  presignedUrl: string;
};

export function useUploadFile(): (file: File) => Promise<UploadedFile> {
  const credentialGetter = useCredentialGetter();
  return async (file) => {
    const client = await getClient(credentialGetter);
    const formData = new FormData();
    formData.append("file", file);
    const { data } = await client.post<{
      s3_uri: string;
      presigned_url: string;
    }>("/upload_file", formData, {
      headers: {
        "Content-Type": "multipart/form-data",
      },
    });
    return { s3uri: data.s3_uri, presignedUrl: data.presigned_url };
  };
}
