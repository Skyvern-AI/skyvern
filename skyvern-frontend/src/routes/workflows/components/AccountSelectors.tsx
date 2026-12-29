import {
  usePageSlots,
  type PowerBICredentialSelectorProps,
} from "@/store/PageSlots";
import { useActiveOrgId } from "@/store/ActiveOrgContext";
import { GoogleOAuthCredentialSelector } from "./GoogleOAuthCredentialSelector";
import {
  GOOGLE_GMAIL_REQUIRED_SCOPES,
  GOOGLE_GMAIL_REPLY_REQUIRED_SCOPES,
  GOOGLE_GMAIL_SEND_REQUIRED_SCOPES,
  GOOGLE_GMAIL_MODIFY_SCOPE,
} from "@/util/googleScopes";

type GmailAccountSelectorProps = Readonly<{
  nodeId: string;
  // "nango" is a retired kind of account: a step saved with one asks for a new account.
  credentialSource: "native" | "nango";
  credentialId: string;
  disabled: boolean;
  onChange: (id: string) => void;
  // send filters the accounts to those that can send; reply also needs read access.
  purpose?: "read" | "send" | "reply" | "organize";
}>;

const GMAIL_SCOPES = {
  read: GOOGLE_GMAIL_REQUIRED_SCOPES,
  send: GOOGLE_GMAIL_SEND_REQUIRED_SCOPES,
  reply: GOOGLE_GMAIL_REPLY_REQUIRED_SCOPES,
  organize: [GOOGLE_GMAIL_MODIFY_SCOPE],
};

export function GmailAccountSelector(props: GmailAccountSelectorProps) {
  const orgId = useActiveOrgId();
  const retired = props.credentialSource === "nango";
  const purpose = props.purpose ?? "read";
  return (
    <div className="ph-no-capture space-y-2" data-private>
      {retired ? (
        <p role="status" className="text-xs text-muted-foreground">
          Saved Gmail account is unavailable. Pick another account.
        </p>
      ) : null}
      <GoogleOAuthCredentialSelector
        key={orgId}
        nodeId={props.nodeId}
        value={retired ? "" : props.credentialId}
        onChange={props.onChange}
        requiredScopes={GMAIL_SCOPES[purpose]}
        gmailSendOnly={purpose === "send" || purpose === "reply"}
        disabled={props.disabled}
        ariaLabel="Gmail account"
        showEmail
        savedAccountRetired={retired}
      />
    </div>
  );
}

export function PowerBIAccountSelector(props: PowerBICredentialSelectorProps) {
  const { powerBICredentialSelector: Selector } = usePageSlots();
  if (Selector) return <Selector {...props} />;
  return (
    <p role="status" className="text-xs text-muted-foreground">
      Power BI connections are unavailable in this environment.
    </p>
  );
}
