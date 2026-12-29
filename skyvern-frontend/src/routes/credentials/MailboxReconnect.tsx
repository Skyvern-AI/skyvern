import { useState } from "react";
import type { AccountToReconnect } from "@/api/types";
import { adminOnlyReason } from "@/components/adminOnlyReason";
import { Button } from "@/components/ui/button";
import { ToastAction } from "@/components/ui/toast";
import { useMailboxCredentials } from "@/hooks/useCanReconnectMailbox";
import { useGoogleConnectInPlace } from "@/hooks/useGoogleConnectInPlace";
import { useMicrosoftConnectInPlace } from "@/hooks/useMicrosoftConnectInPlace";
import { isTeammatesAccount } from "@/util/isTeammatesAccount";

function useReconnect({ provider, connection_id }: AccountToReconnect) {
  const { isAdmin, credentials } = useMailboxCredentials(provider);
  const connection = credentials.find(({ id }) => id === connection_id);
  const refusal = !isAdmin
    ? adminOnlyReason("reconnect an account")
    : connection && isTeammatesAccount(connection)
      ? "Only the person who connected this account can reconnect it."
      : null;
  return { connection, refusal };
}

export function MailboxReconnectTitle({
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

export function MailboxReconnectDescription({
  account,
}: {
  account: AccountToReconnect;
}) {
  const { refusal } = useReconnect(account);
  const name = account.provider === "outlook" ? "Outlook" : "Gmail";
  return (
    <>
      This login gets its code from that {name} account.{" "}
      {refusal ?? "Reconnect it, and the test starts again."}
    </>
  );
}

export function MailboxReconnectButton({
  account,
  onConnected,
  inToast = false,
}: {
  account: AccountToReconnect;
  onConnected: () => void;
  inToast?: boolean;
}) {
  const { connection, refusal } = useReconnect(account);
  const google = useGoogleConnectInPlace(onConnected);
  const microsoft = useMicrosoftConnectInPlace(onConnected);
  const [connecting, setConnecting] = useState(false);
  if (refusal) return null;

  async function reconnect() {
    setConnecting(true);
    try {
      if (account.provider === "outlook") {
        await microsoft.connect(connection);
      } else {
        await google.connect({
          integrationId: "gmail",
          scopeProfile: "gmail",
          credentialId: account.connection_id,
        });
      }
    } finally {
      setConnecting(false);
    }
  }

  const label = "Reconnect";
  // Without the connection, Microsoft's sign-in would add a new account.
  const disabled =
    connecting || (account.provider === "outlook" && !connection);
  return inToast ? (
    <ToastAction
      altText={label}
      disabled={disabled}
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
      disabled={disabled}
      onClick={reconnect}
    >
      {label}
    </Button>
  );
}
