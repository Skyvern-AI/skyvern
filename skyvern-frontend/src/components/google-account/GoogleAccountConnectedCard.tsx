import {
  type RefObject,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import { Cross2Icon } from "@radix-ui/react-icons";
import type { GoogleOAuthCredential } from "@/api/types";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Skeleton } from "@/components/ui/skeleton";
import { useGoogleOAuthCredentials } from "@/hooks/useGoogleOAuthCredentials";
import { useIsBelowMd } from "@/hooks/useIsBelowMd";
import { AccountSharingMenu } from "./AccountSharingMenu";
import { useAccountOrganization } from "./useAccountSharing";
import { useConnectedAccountStore } from "./connectedAccountStore";

// The server refuses a longer name.
const MAX_NAME_LENGTH = 128;

// An open modal dialog takes every click on the rest of the page.
function subscribeToModal(onChange: () => void) {
  const observer = new MutationObserver(onChange);
  observer.observe(document.body, {
    attributes: true,
    attributeFilter: ["style"],
  });
  return () => observer.disconnect();
}
const isModalOpen = () => document.body.style.pointerEvents === "none";

function AccountForm({
  credential,
  focusAtOpen,
  onSave,
  onClose,
}: {
  credential: GoogleOAuthCredential;
  focusAtOpen: RefObject<Element | null>;
  onSave: (name: string) => void;
  onClose: () => void;
}) {
  const [name, setName] = useState(credential.credential_name);
  const nameAtOpen = useRef(name);
  const input = useRef<HTMLInputElement>(null);
  const { visible, personal } = useAccountOrganization();
  // The name is saved however the card goes away, also when the card of the next account replaces it.
  const save = useRef(() => {});
  save.current = () => {
    const typed = name.trim();
    if (
      typed &&
      typed !== nameAtOpen.current &&
      typed !== credential.credential_name
    )
      onSave(typed);
  };
  useEffect(() => () => save.current(), []);
  useEffect(() => {
    // While the account loaded, the person may have gone to another field, which then keeps the focus.
    const active = document.activeElement;
    if (active !== document.body && active !== focusAtOpen.current) return;
    const select = () => {
      input.current?.focus({ preventScroll: true });
      input.current?.select();
    };
    select();
    // Google's window closes a moment after the card opens; only then the page has the focus.
    if (document.hasFocus()) return;
    window.addEventListener("focus", select, { once: true });
    return () => window.removeEventListener("focus", select);
  }, [focusAtOpen]);
  return (
    <form
      onSubmit={(event) => {
        event.preventDefault();
        onClose();
      }}
      onKeyDown={(event) => {
        if (
          event.key === "Escape" &&
          event.currentTarget.contains(event.target as Node)
        ) {
          event.stopPropagation();
          onClose();
        }
      }}
    >
      <button
        className="absolute right-4 top-4 grid size-6 place-items-center rounded text-muted-foreground hover:text-foreground max-md:size-10"
        type="button"
        aria-label="Close"
        onClick={onClose}
      >
        <Cross2Icon className="size-4" />
      </button>
      <bdi
        className="ph-no-capture mt-1 block truncate pr-6 text-sm text-muted-foreground"
        data-private
      >
        {credential.email_address}
      </bdi>
      <label className="mt-4 block text-xs font-medium text-muted-foreground max-md:text-[13px]">
        Name
        <Input
          ref={input}
          className="ph-no-capture mt-1.5 font-normal text-foreground max-md:h-11 max-md:text-base"
          data-private
          maxLength={MAX_NAME_LENGTH}
          value={name}
          onChange={(event) => setName(event.target.value)}
        />
      </label>
      {visible && !personal && (
        <div className="mt-3 space-y-1.5">
          <div className="text-xs font-medium text-muted-foreground max-md:text-[13px]">
            Who can use it
          </div>
          <AccountSharingMenu credential={credential} variant="field" />
        </div>
      )}
      <div className="mt-4 flex justify-end">
        <Button type="submit" className="max-md:h-11">
          Done
        </Button>
      </div>
    </form>
  );
}

export function GoogleAccountConnectedCard() {
  const { openId, shownId, leaving, close } = useConnectedAccountStore();
  const { credentials, isFetching, isSuccess, error, renameCredentialAsync } =
    useGoogleOAuthCredentials({ includeEmail: true, enabled: openId !== null });
  const credential = credentials.find((item) => item.id === openId);
  const modalOpen = useSyncExternalStore(subscribeToModal, isModalOpen);
  // The card waits for an open dialog, and for a sign-in that is about to take the page. Once it is there, it stays.
  useEffect(() => {
    if (!modalOpen && leaving === 0)
      useConnectedAccountStore.setState({ shownId: openId });
  }, [modalOpen, leaving, openId]);
  const shown = openId !== null && shownId === openId;
  const phone = useIsBelowMd();
  const [offset, setOffset] = useState(0);
  useEffect(() => {
    if (!shown || !phone) return;
    const update = () => {
      const bar = document.querySelector<HTMLElement>(
        "[data-phone-action-bar]",
      );
      setOffset(bar ? bar.offsetHeight : 0);
    };
    update();
    const observer = new MutationObserver(update);
    observer.observe(document.body, { subtree: true, childList: true });
    window.addEventListener("resize", update);
    return () => {
      observer.disconnect();
      window.removeEventListener("resize", update);
    };
  }, [shown, phone]);
  const focusAtOpen = useRef<Element | null>(null);
  useLayoutEffect(() => {
    if (!shown) return;
    const previous = document.activeElement;
    focusAtOpen.current = previous;
    return () => {
      // The card is gone here. A field that the person went to in the meantime keeps the focus.
      if (document.activeElement !== document.body) return;
      if (previous instanceof HTMLElement && previous.isConnected)
        previous.focus({ preventScroll: true });
    };
  }, [shown]);
  useEffect(() => {
    if (openId && !credential && !isFetching && isSuccess) close();
  }, [openId, credential, isFetching, isSuccess, close]);
  // After a failed load it comes back with the next one that works.
  if (!shown || (!credential && error)) return null;
  const bottom = `calc(var(--phone-tab-bar-height, 0px) + ${offset + 12}px)`;
  return (
    <section
      role="dialog"
      aria-labelledby="connected-google-account"
      data-connected-account-card
      className="fixed bottom-5 right-5 z-50 w-[380px] rounded-xl border border-input bg-slate-elevation2 p-5 text-foreground shadow-2xl max-md:inset-x-3 max-md:w-auto max-md:overflow-y-auto"
      style={
        phone
          ? { bottom, maxHeight: `calc(100dvh - ${bottom} - 12px)` }
          : undefined
      }
    >
      <h2
        className="pr-8 text-base font-semibold"
        id="connected-google-account"
      >
        Google account connected
      </h2>
      {credential ? (
        <AccountForm
          key={openId}
          credential={credential}
          focusAtOpen={focusAtOpen}
          onClose={close}
          onSave={(credentialName) => {
            useConnectedAccountStore.setState({
              saving: renameCredentialAsync({
                credentialId: credential.id,
                credentialName,
                silent: true,
              }).catch(() => undefined),
            });
          }}
        />
      ) : (
        <Skeleton className="mt-4 h-24" />
      )}
    </section>
  );
}
