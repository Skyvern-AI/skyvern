import { useCredentialQuery } from "../../hooks/useCredentialQuery";
import { useCredentialsQuery } from "../../hooks/useCredentialsQuery";
import { useHasCapability } from "@/store/PageSlots";
import { HIDDEN, safeSentence, safeWords, typedCode } from "./actionWords";
import type { BlockInPane } from "./BlockResultViews";
import { hostOf } from "./blockResult";
import { StepFailure } from "./StepFailure";
import { UpdateLogin } from "./UpdateLogin";

const CODE_SOURCE = {
  authenticator:
    "The six-digit code came from the authenticator key saved with this login.",
  email: "The code came by email.",
  text: "The code came by text message.",
  passkey: "Signed in with the passkey saved with this login.",
  none: null,
};

function useSavedLogin(id?: string) {
  const canList = useHasCapability("credential.list");
  const { data } = useCredentialsQuery({
    enabled: Boolean(id) && canList,
    page_size: 100,
  });
  const found = data?.find((item) => item.credential_id === id);
  const { data: other } = useCredentialQuery(id, {
    enabled: Boolean(id && !found && data?.length === 100),
    retry: false,
  });
  return found ?? other;
}

export function LoginAnswer({
  result,
  address,
}: {
  result: BlockInPane;
  address: string | null;
}) {
  const { block, view, loginId } = result;
  const login = useSavedLogin(loginId);
  if (view?.failed) {
    return (
      <div className="shrink-0">
        <StepFailure
          status={block.status}
          reason={safeSentence(view.sentence) ?? HIDDEN}
          detail={safeSentence(view.detail)}
        />
        {login && <UpdateLogin login={login} runOver={result.runOver} />}
      </div>
    );
  }
  const name = safeWords(login?.name);
  const host = safeWords(hostOf(address));
  const credential = login?.credential;
  const source =
    credential && "totp_type" in credential && block.actions?.some(typedCode)
      ? CODE_SOURCE[credential.totp_type]
      : null;
  return (
    <div className="shrink-0 space-y-3">
      <h2 className="break-words text-xl leading-relaxed">
        Signed in
        {name || host ? (
          <>
            {name ? " as " : " to "}
            <strong className="font-semibold">{name ?? host}</strong>
          </>
        ) : null}
      </h2>
      {source && <p className="text-sm text-muted-foreground">{source}</p>}
    </div>
  );
}
