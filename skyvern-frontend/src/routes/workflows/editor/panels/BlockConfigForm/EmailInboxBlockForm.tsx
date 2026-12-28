import { useReactFlow } from "@xyflow/react";
import { useEffect, useMemo } from "react";

import { usePendingCommitsStore } from "@/store/PendingCommitsStore";

import { type AppNode, isWorkflowBlockNode } from "../../nodes";
import { EmailInboxEditor } from "../../nodes/EmailInboxNode/EmailInboxEditor";
import { type EmailInboxNode } from "../../nodes/EmailInboxNode/types";
import { useDebouncedSidebarSave } from "../useDebouncedSidebarSave";

function EmailInboxBlockForm({ blockId }: { blockId: string }) {
  const rf = useReactFlow<AppNode>();
  const node = rf.getNode(blockId);
  if (!node || !isWorkflowBlockNode(node) || node.type !== "emailInbox") {
    return null;
  }
  return (
    <EmailInboxBlockFormBody blockId={blockId} node={node as EmailInboxNode} />
  );
}

function EmailInboxBlockFormBody({
  blockId,
  node,
}: {
  blockId: string;
  node: EmailInboxNode;
}) {
  const data = node.data;

  const value = useMemo(
    () => ({
      emailClient: data.emailClient,
      credentialId: data.credentialId,
      credentialSource: data.credentialSource,
      connectionId: data.connectionId,
      folder: data.folder,
      prompt: data.prompt,
      sender: data.sender,
      subject: data.subject,
      newerThanDays: data.newerThanDays,
      maxResults: data.maxResults,
      includeBody: data.includeBody,
      downloadAttachments: data.downloadAttachments,
      unreadOnly: data.unreadOnly,
      skipLabel: data.skipLabel,
      receivedSinceRunStart: data.receivedSinceRunStart,
      receivedAfter: data.receivedAfter,
      maxWaitSeconds: data.maxWaitSeconds,
      skipKnownSenders: data.skipKnownSenders,
      parameterKeys: data.parameterKeys,
    }),
    [
      data.emailClient,
      data.credentialId,
      data.credentialSource,
      data.connectionId,
      data.folder,
      data.prompt,
      data.sender,
      data.subject,
      data.newerThanDays,
      data.maxResults,
      data.includeBody,
      data.downloadAttachments,
      data.unreadOnly,
      data.skipLabel,
      data.receivedSinceRunStart,
      data.receivedAfter,
      data.maxWaitSeconds,
      data.skipKnownSenders,
      data.parameterKeys,
    ],
  );
  const { commit } = useDebouncedSidebarSave<typeof value>({
    blockId,
    value,
  });

  useEffect(() => {
    const store = usePendingCommitsStore.getState();
    store.register(blockId, commit);
    return () => store.unregister(blockId);
  }, [blockId, commit]);

  return <EmailInboxEditor blockId={blockId} />;
}

export { EmailInboxBlockForm };
