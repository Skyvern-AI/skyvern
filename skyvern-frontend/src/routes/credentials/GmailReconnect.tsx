import { useState } from "react";
import type { AccountToReconnect } from "@/api/types";
import { adminOnlyReason } from "@/components/adminOnlyReason";
import { Button } from "@/components/ui/button";
import { ToastAction } from "@/components/ui/toast";
import { isTeammatesGoogleAccount } from "@/hooks/useCanReconnectGmail";
import { useGoogleConnectInPlace } from "@/hooks/useGoogleConnectInPlace";
import { useGoogleOAuthCredentials } from "@/hooks/useGoogleOAuthCredentials";
import { useHasCapability } from "@/store/PageSlots";

function useReconnectRefusal(account: AccountToReconnect): string | null {
  const isAdmin = useHasCapability("google_oauth.authorize");
  const { credentials } = useGoogleOAuthCredentials({ enabled: isAdmin });
  if (!isAdmin) return adminOnlyReason("reconnect an account");
  const connection = credentials.find(({ id }) => id === account.connection_id);
  return connection && isTeammatesGoogleAccount(connection)
    ? "Only the person who connected this account can reconnect it."
    : null;
}

export function GmailReconnectTitle({
  account,
}: {
  account: AccountToReconnect;
}) {
  return (
    <span className="min-w-0 [overflow-wrap:anywhere]">
      Skyvern can't read{" "}
      <span className="ph-no-capture" data-private>
        {account.email_address}
      </span>{" "}
      any more
    </span>
  );
}

export function GmailReconnectDescription({
  account,
}: {
  account: AccountToReconnect;
}) {
  const refusal = useReconnectRefusal(account);
  return (
    <>
      This login gets its code from that Gmail account.{" "}
      {refusal ?? "Reconnect it, and the test starts again."}
    </>
  );
}

export function GmailReconnectButton({
  account,
  onConnected,
  inToast = false,
}: {
  account: AccountToReconnect;
  onConnected: () => void;
  inToast?: boolean;
}) {
  const refusal = useReconnectRefusal(account);
  const { connect } = useGoogleConnectInPlace(onConnected);
  const [connecting, setConnecting] = useState(false);
  if (refusal) return null;

  async function reconnect() {
    setConnecting(true);
    try {
      await connect({
        integrationId: "gmail",
        scopeProfile: "gmail",
        credentialId: account.connection_id,
      });
    } finally {
      setConnecting(false);
    }
  }

  const label = "Reconnect";
  return inToast ? (
    <ToastAction
      altText={label}
      disabled={connecting}
      onClick={(event) => {
        // Closing the toast would unmount the popup listener.
        event.preventDefault();
        void reconnect();
      }}
    >
      {label}
    </ToastAction>
  ) : (
    <Button
      type="button"
      size="sm"
      className="my-2"
      disabled={connecting}
      onClick={reconnect}
    >
      {label}
    </Button>
  );
}
