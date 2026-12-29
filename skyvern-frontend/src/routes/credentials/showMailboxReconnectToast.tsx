import type { AccountToReconnect } from "@/api/types";
import { toast } from "@/components/ui/use-toast";
import {
  MailboxReconnectButton,
  MailboxReconnectDescription,
  MailboxReconnectTitle,
} from "./MailboxReconnect";

let closeShown: (() => void) | undefined;

export function closeMailboxReconnectToast() {
  closeShown?.();
  closeShown = undefined;
}

export function showMailboxReconnectToast(
  account: AccountToReconnect,
  restartTest: () => void,
) {
  const { dismiss } = toast({
    title: <MailboxReconnectTitle account={account} />,
    description: <MailboxReconnectDescription account={account} />,
    action: (
      <MailboxReconnectButton
        account={account}
        inToast
        onConnected={() => {
          closeMailboxReconnectToast();
          restartTest();
        }}
      />
    ),
    variant: "destructive",
    duration: Infinity,
  });
  closeShown = dismiss;
}
