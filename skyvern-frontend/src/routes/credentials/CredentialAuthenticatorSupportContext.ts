import {
  createContext,
  createElement,
  useContext,
  type ReactNode,
} from "react";
import type { CredentialGetter } from "@/api/AxiosClient";
import type { PasswordCredential } from "@/api/types";
import type { AuthenticatorApp } from "./authenticatorApps";

export const BUILT_IN_METHODS = [
  { value: "none", label: "Off" },
  { value: "authenticator", label: "Authenticator app" },
  { value: "email", label: "Email" },
  { value: "text", label: "Text message" },
];

type CredentialAdditionalTwoFactorState = Record<
  string,
  string | number | boolean
>;

type CredentialAdditionalTwoFactorMethod = {
  value: string;
  requestType: PasswordCredential["totp_type"];
  label: string;
  supportsInlineTest?: boolean;
  saveBeforeCredentialUpdate?: boolean;
  initialState?: CredentialAdditionalTwoFactorState;
  gate?: {
    locked: boolean;
    badgeLabel: string;
    description: ReactNode;
    cta: {
      label: string;
      href: string;
    };
  };
  renderFields: (props: {
    state: CredentialAdditionalTwoFactorState;
    setState: (next: CredentialAdditionalTwoFactorState) => void;
    configured: boolean;
    validationErrorId?: string;
  }) => ReactNode;
  validate: (
    state: CredentialAdditionalTwoFactorState,
    context: { isEditMode: boolean; configured: boolean },
  ) => string | null;
  onSaved: (args: {
    credentialId: string;
    state: CredentialAdditionalTwoFactorState;
    wasSelected: boolean;
    previouslyConfigured: boolean;
    credentialGetter: CredentialGetter | null;
  }) => Promise<void>;
};

type CredentialAuthenticatorSupport = {
  authenticatorApps?: readonly AuthenticatorApp[];
  readsAppCodes?: boolean;
  additionalTwoFactorMethods?: CredentialAdditionalTwoFactorMethod[];
};

const CredentialAuthenticatorSupportContext =
  createContext<CredentialAuthenticatorSupport>({});

function CredentialAuthenticatorSupportProvider({
  children,
  value,
}: {
  children: ReactNode;
  value: CredentialAuthenticatorSupport;
}) {
  return createElement(
    CredentialAuthenticatorSupportContext.Provider,
    { value },
    children,
  );
}

function useCredentialAuthenticatorSupport() {
  return useContext(CredentialAuthenticatorSupportContext);
}

export {
  CredentialAuthenticatorSupportProvider,
  useCredentialAuthenticatorSupport,
};
export type {
  CredentialAdditionalTwoFactorMethod,
  CredentialAdditionalTwoFactorState,
};
