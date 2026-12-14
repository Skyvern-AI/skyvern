import type { Node } from "@xyflow/react";
import { NodeBaseData } from "../types";
import { debuggableWorkflowBlockTypes } from "@/routes/workflows/types/workflowTypes";

export type FileUploadNodeData = NodeBaseData & {
  path: string;
  prompt: string | null;
  editable: boolean;
  storageType: "s3" | "azure" | "google_drive" | "sftp";
  s3Bucket: string | null;
  awsAccessKeyId: string | null;
  awsSecretAccessKey: string | null;
  regionName: string | null;
  endpointUrl: string | null;
  azureStorageAccountName: string | null;
  azureStorageAccountKey: string | null;
  azureTenantId: string | null;
  azureClientId: string | null;
  azureClientSecret: string | null;
  azureBlobContainerName: string | null;
  googleCredentialId: string | null;
  googleDriveFolderId: string | null;
  googleDriveSaveAsSheet: boolean;
  sftpHost: string | null;
  sftpPort: string | null;
  sftpUsername: string | null;
  sftpPassword: string | null;
  sftpPrivateKey: string | null;
  sftpPrivateKeyPassphrase: string | null;
  sftpRemotePath: string | null;
  sftpHostKey: string | null;
};

export type FileUploadNode = Node<FileUploadNodeData, "fileUpload">;

export const fileUploadNodeDefaultData: FileUploadNodeData = {
  debuggable: debuggableWorkflowBlockTypes.has("upload_to_s3"),
  editable: true,
  storageType: "s3",
  label: "",
  path: "{{ workflow_run_id }}",
  prompt: null,
  s3Bucket: null,
  awsAccessKeyId: null,
  awsSecretAccessKey: null,
  regionName: null,
  endpointUrl: null,
  azureStorageAccountName: null,
  azureStorageAccountKey: null,
  azureTenantId: null,
  azureClientId: null,
  azureClientSecret: null,
  azureBlobContainerName: null,
  googleCredentialId: null,
  googleDriveFolderId: null,
  googleDriveSaveAsSheet: false,
  sftpHost: null,
  sftpPort: null,
  sftpUsername: null,
  sftpPassword: null,
  sftpPrivateKey: null,
  sftpPrivateKeyPassphrase: null,
  sftpRemotePath: null,
  sftpHostKey: null,
  continueOnFailure: false,
  model: null,
} as const;
