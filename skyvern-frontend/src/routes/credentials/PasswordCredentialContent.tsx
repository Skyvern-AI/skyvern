import { CredentialForwardingAddress } from "@/components/emailForwarding/CredentialForwardingAddress";
import * as PopoverPrimitive from "@radix-ui/react-popover";
import { ReloadIcon } from "@radix-ui/react-icons";
import { KeyIcon } from "@/components/icons/KeyIcon";
import { QRCodeIcon } from "@/components/icons/QRCodeIcon";
import { SelectPortalContainer } from "@/components/ui/select";
import { googleAuthenticator, readSetupCode } from "./authenticatorApps";
import { ConnectedEmailAccountPicker } from "@/components/ConnectedEmailAccountPicker";
import {
  Field,
  Hint,
  MenuField,
  MenuOption,
  Setting,
} from "./credentialWindow/CredentialWindow";
import CloudContext from "@/store/CloudContext";
import { useForwardingCapability } from "@/hooks/useEmailForwarding";
import { TwilioPhoneNumberPicker } from "@/routes/integrations/twilio/TwilioPhoneNumberPicker";
import {
  useCallback,
  useContext,
  useEffect,
  useId,
  useRef,
  useState,
} from "react";
import {
  type CredentialAdditionalTwoFactorState,
  useCredentialAuthenticatorSupport,
} from "./CredentialAuthenticatorSupportContext";
import { decodeQrCodeImage } from "./decodeQrCodeImage";
import { type AuthenticatorSaveError } from "./authenticatorSaveError";

type PasswordCredentialContentValues = {
  username: string;
  password: string;
  totp: string;
  totp_type: string;
  totp_identifier: string;
};

type Props = {
  credentialId?: string;
  savedTotpType?: string;
  values: PasswordCredentialContentValues;
  hasTotp?: boolean;
  onChange: (values: PasswordCredentialContentValues) => void;
  /** Login page URL value — when onUrlChange is provided, a URL field is rendered after Name */
  url?: string;
  onUrlChange?: (url: string) => void;
  urlRequired?: boolean;
  /** Disable the URL input (e.g. during test) */
  urlDisabled?: boolean;
  extraSites?: string[];
  onExtraSitesChange?: (sites: string[]) => void;
  connectedVaultSites?: boolean;
  noPassword?: boolean;
  onNoPasswordChange?: (checked: boolean) => void;
  valuesEdited?: boolean;
  /** Called when Enter is pressed in the password field */
  onPasswordEnter?: () => void;
  editMode?: boolean;
  additionalTwoFactorStates?: Record<
    string,
    CredentialAdditionalTwoFactorState
  >;
  onAdditionalTwoFactorStateChange?: (
    methodValue: string,
    next: CredentialAdditionalTwoFactorState,
  ) => void;
  additionalTwoFactorError?: string | null;
  onForwardingAddressChange?: (identifier: string) => void;
  onForwardingActionPendingChange?: (pending: boolean) => void;
  totpError?: string | null;
  /** Server-side authenticator setup error surfaced inline near the key field */
  authenticatorSaveError?: AuthenticatorSaveError | null;
};

const BUILT_IN_METHODS = [
  { value: "none", label: "Off" },
  { value: "authenticator", label: "Authenticator app" },
  { value: "email", label: "Email" },
  { value: "text", label: "Text message" },
];

function WhereIsTheKey() {
  const { authenticatorApps = [] } = useCredentialAuthenticatorSupport();
  const container = useContext(SelectPortalContainer);
  return (
    <PopoverPrimitive.Root>
      <PopoverPrimitive.Trigger className="cw-link">
        Where do I find it?
      </PopoverPrimitive.Trigger>
      <PopoverPrimitive.Portal container={container}>
        <PopoverPrimitive.Content
          className="cw-where"
          align="end"
          alignOffset={-14}
          sideOffset={36}
          aria-label="Where to find the setup key"
        >
          <p>
            The website’s security settings show it when you add your app.
            Already added? Add the app again and scan its QR code with your
            phone too.
          </p>
          {authenticatorApps.length > 0 && (
            <>
              <p>For these apps, click this in those settings first:</p>
              <ul>
                {authenticatorApps.map(({ name, logo, step }) => (
                  <li key={name}>
                    <img src={logo} alt="" />
                    <span>{name}</span>
                    <span>{step}</span>
                  </li>
                ))}
              </ul>
            </>
          )}
        </PopoverPrimitive.Content>
      </PopoverPrimitive.Portal>
    </PopoverPrimitive.Root>
  );
}

type KeySource = "typed" | "paste" | "image";

const qrButtonLabel = "Choose a picture of the QR code";

function PasswordCredentialContent({
  credentialId,
  savedTotpType = "none",
  values,
  hasTotp,
  onChange,
  url,
  onUrlChange,
  urlRequired,
  urlDisabled,
  extraSites,
  onExtraSitesChange,
  connectedVaultSites,
  noPassword = false,
  onNoPasswordChange,
  valuesEdited = false,
  onPasswordEnter,
  editMode,
  additionalTwoFactorStates = {},
  onAdditionalTwoFactorStateChange,
  additionalTwoFactorError,
  onForwardingAddressChange,
  onForwardingActionPendingChange,
  totpError,
  authenticatorSaveError,
}: Props) {
  const isCloud = useContext(CloudContext);
  const forwardingEnabled = useForwardingCapability("list");
  const {
    additionalTwoFactorMethods = [],
    authenticatorApps = [],
    readsAppCodes = false,
  } = useCredentialAuthenticatorSupport();
  const { username, password, totp, totp_type, totp_identifier } = values;
  const savedAuthenticator = editMode && savedTotpType === "authenticator";
  const menuApps = [googleAuthenticator, ...authenticatorApps];
  const vendor = authenticatorApps.find(
    ({ id }) => id === authenticatorSaveError?.vendor?.toLowerCase(),
  );
  const enterpriseUpgradeError =
    authenticatorSaveError?.code === "enterprise_required";
  const enterpriseUpgradeMessage = vendor
    ? `${vendor.name} requires a Skyvern enterprise plan.`
    : authenticatorSaveError?.message;
  const validationErrorId = useId();
  const identifierId = useId();
  const uploadId = useId();
  const setupKeyId = useId();
  const [passwordTouched, setPasswordTouched] = useState(false);
  const [keySource, setKeySource] = useState<KeySource | null>(null);
  const [replacePasskey, setReplacePasskey] = useState(false);
  const [lockedMethodValue, setLockedMethodValue] = useState<string | null>(
    null,
  );
  const lockedGate = additionalTwoFactorMethods.find(
    ({ value, gate }) =>
      value === lockedMethodValue && value !== savedTotpType && gate?.locked,
  )?.gate;
  useEffect(() => {
    if (!lockedGate) setLockedMethodValue(null);
  }, [lockedGate]);

  const [qrCodeScanError, setQrCodeScanError] = useState<string | null>(null);
  const [isScanningQrCode, setIsScanningQrCode] = useState(false);
  const qrCodeInputRef = useRef<HTMLInputElement>(null);
  const authenticatorKeyErrorId = useId();
  const enterpriseUpgradeErrorId = useId();

  const destructiveAuthenticatorMessages = [
    totpError,
    qrCodeScanError,
    !enterpriseUpgradeError && authenticatorSaveError?.message,
  ].filter(Boolean);
  const hasAuthenticatorKeyError = Boolean(
    destructiveAuthenticatorMessages.length,
  );
  const authenticatorKeyDescriptionIds = [
    hasAuthenticatorKeyError ? authenticatorKeyErrorId : null,
    enterpriseUpgradeError ? enterpriseUpgradeErrorId : null,
  ]
    .filter(Boolean)
    .join(" ");

  const showKey = totp_type === "authenticator";
  const masked = savedAuthenticator && !keySource && !valuesEdited && !totp;
  const code =
    showKey && (keySource === "paste" || keySource === "image")
      ? readSetupCode(totp, readsAppCodes, authenticatorApps)
      : null;
  const readOnly = masked || Boolean(code);
  const hasValue = masked || Boolean(totp);
  const selectedMethod = additionalTwoFactorMethods.find(
    ({ value }) => value === totp_type,
  );
  const canReplacePasskey =
    selectedMethod?.requestType === "passkey" &&
    savedTotpType === totp_type &&
    !replacePasskey;
  const updateValues = useCallback(
    (updates: Partial<PasswordCredentialContentValues>) => {
      onChange({ ...values, ...updates });
    },
    [onChange, values],
  );

  // A gate can resolve after a user selects an additional method. Do not keep
  // a newly selected method pending once its gate locks; otherwise save maps
  // the unsupported value to "none" and silently drops the entered material.
  useEffect(() => {
    if (!selectedMethod?.gate?.locked || savedTotpType === selectedMethod.value)
      return;
    setLockedMethodValue(selectedMethod.value);
    updateValues({ totp: "", totp_type: "none", totp_identifier: "" });
    onAdditionalTwoFactorStateChange?.(selectedMethod.value, {
      ...selectedMethod.initialState,
    });
  }, [
    selectedMethod,
    savedTotpType,
    onAdditionalTwoFactorStateChange,
    updateValues,
  ]);

  const handleTotpMethodChange = (method: string) => {
    const additional = additionalTwoFactorMethods.find(
      ({ value }) => value === method,
    );
    if (additional?.gate?.locked && savedTotpType !== method) {
      setLockedMethodValue(method);
      return;
    }
    setLockedMethodValue(null);
    setQrCodeScanError(null);
    updateValues({
      totp: method === "authenticator" ? totp : "",
      totp_type: method,
      totp_identifier:
        method === "email"
          ? username
          : method === "authenticator"
            ? totp_identifier
            : "",
    });
  };

  const handleAuthenticatorTotpChange = (value: string, source: KeySource) => {
    setKeySource(source);
    setQrCodeScanError(null);
    updateValues({ totp: value, totp_type: "authenticator" });
  };

  const startReplacingKey = () => {
    handleAuthenticatorTotpChange("", "typed");
    document.getElementById(setupKeyId)?.focus();
  };

  const latestKeyChange = useRef(handleAuthenticatorTotpChange);
  useEffect(() => {
    latestKeyChange.current = handleAuthenticatorTotpChange;
  });
  const scanImage = async (file: File) => {
    if (isScanningQrCode) return;
    const input = qrCodeInputRef.current;
    setIsScanningQrCode(true);
    setQrCodeScanError(null);
    try {
      const qrCodeValue = await decodeQrCodeImage(file);
      if (input && input === qrCodeInputRef.current)
        latestKeyChange.current(qrCodeValue, "image");
    } catch (caught) {
      if (input !== qrCodeInputRef.current) return;
      setQrCodeScanError(
        caught instanceof Error
          ? caught.message
          : "Unable to scan that QR code. Paste the setup key instead.",
      );
    } finally {
      setIsScanningQrCode(false);
    }
  };

  const identifierLabel =
    totp_type === "email"
      ? "Email address that gets the codes"
      : "Phone number that gets the codes";
  return (
    <>
      {onUrlChange && (
        <Field
          wide
          label="Sign-in page"
          aria-required={urlRequired}
          type="url"
          value={url ?? ""}
          onChange={(event) => onUrlChange(event.target.value)}
          placeholder="https://portal.example.com/login"
          disabled={urlDisabled}
          action={
            editMode &&
            extraSites && (
              <Hint
                text={
                  connectedVaultSites
                    ? "This login's websites come from its connected vault. Add them there."
                    : "Skyvern only enters this password on the websites you list."
                }
              >
                <button
                  type="button"
                  className="cw-link"
                  disabled={urlDisabled}
                  aria-disabled={connectedVaultSites}
                  onClick={() => {
                    if (!connectedVaultSites)
                      onExtraSitesChange?.([...extraSites, ""]);
                  }}
                >
                  Allow another website
                </button>
              </Hint>
            )
          }
        />
      )}
      {extraSites?.map((site, index) => (
        <Field
          key={index}
          wide
          label="Also allowed on"
          type="url"
          value={site}
          disabled={urlDisabled || connectedVaultSites}
          onPaste={(event) => {
            if (urlDisabled || connectedVaultSites) return;
            const text = event.clipboardData.getData("text/plain");
            if (!/[\r\n]/.test(text)) return;
            event.preventDefault();
            const sites = text
              .split(/[\r\n]+/)
              .map((line) => line.trim())
              .filter(Boolean);
            if (sites.length)
              onExtraSitesChange?.([
                ...extraSites.slice(0, index),
                ...sites,
                ...extraSites.slice(index + 1),
              ]);
          }}
          onChange={(event) =>
            onExtraSitesChange?.(
              extraSites.map((item, i) =>
                i === index ? event.target.value : item,
              ),
            )
          }
          action={
            !connectedVaultSites && (
              <button
                type="button"
                className="cw-link"
                disabled={urlDisabled}
                onClick={() =>
                  onExtraSitesChange?.(extraSites.filter((_, i) => i !== index))
                }
              >
                Remove
              </button>
            )
          }
        />
      ))}
      <Field
        label="Username or email"
        data-tour="credential-username"
        value={username}
        placeholder={editMode ? undefined : "ops@example.com"}
        onChange={(event) => {
          const next = event.target.value;
          updateValues({
            username: next,
            ...(totp_type === "email" &&
            username !== "" &&
            totp_identifier === username
              ? { totp_identifier: next }
              : {}),
          });
        }}
      />
      <Field
        label="Password"
        data-tour="credential-password"
        type="password"
        value={password}
        saved={editMode ? "Type a new password" : undefined}
        replaceHint="Skyvern never shows a saved password. Type a new one to replace it."
        placeholder={noPassword ? "No password" : undefined}
        onFocus={() => setPasswordTouched(true)}
        onChange={(event) => updateValues({ password: event.target.value })}
        onKeyDown={(event) => {
          if (event.key === "Enter" && !event.nativeEvent.isComposing) {
            event.preventDefault();
            onPasswordEnter?.();
          }
        }}
      />
      {editMode && (passwordTouched || noPassword) && onNoPasswordChange && (
        <Setting
          label="This login has no password"
          checked={noPassword}
          onChange={onNoPasswordChange}
        />
      )}
      <MenuField
        half={showKey}
        label="Two Factor Authentication"
        value={totp_type}
        onChange={handleTotpMethodChange}
        onOpen={() => setLockedMethodValue(null)}
        selected={
          selectedMethod?.label ??
          BUILT_IN_METHODS.find(({ value }) => value === totp_type)?.label
        }
        action={
          canReplacePasskey && (
            <button
              type="button"
              className="cw-link"
              onClick={() => setReplacePasskey(true)}
            >
              Replace passkey
            </button>
          )
        }
      >
        {BUILT_IN_METHODS.map((method) => (
          <MenuOption
            key={method.value}
            {...method}
            badge={
              method.value === "authenticator" && (
                <span className="cw-logos">
                  <span className="sr-only">
                    {menuApps.map(({ name }) => name).join(", ")}
                  </span>
                  {menuApps.map(({ id, logo }) => (
                    <img key={id} src={logo} alt="" />
                  ))}
                </span>
              )
            }
          />
        ))}
        {additionalTwoFactorMethods.map((method) => (
          <MenuOption
            key={method.value}
            value={method.value}
            label={method.label}
            badge={
              method.gate?.locked && savedTotpType !== method.value
                ? method.gate.badgeLabel
                : undefined
            }
          />
        ))}
      </MenuField>
      {showKey && (
        <>
          <Field
            id={setupKeyId}
            label="Setup key"
            type={readOnly ? "text" : "password"}
            hideEye={!totp || keySource === "image"}
            eyeLabel="Toggle setup key visibility"
            value={code?.text ?? totp}
            readOnly={readOnly}
            mark={
              hasValue &&
              (code?.app ? (
                <img src={code.app.logo} alt={code.app.name} />
              ) : (
                <KeyIcon />
              ))
            }
            className={code?.problem ? "cw-error" : undefined}
            onClick={masked ? startReplacingKey : undefined}
            onChange={(event) =>
              handleAuthenticatorTotpChange(event.target.value, "typed")
            }
            placeholder={
              masked
                ? "••••••••••"
                : hasValue
                  ? undefined
                  : savedAuthenticator && valuesEdited
                    ? "Paste the key again"
                    : "Paste the key or a QR code"
            }
            aria-invalid={hasAuthenticatorKeyError}
            aria-describedby={authenticatorKeyDescriptionIds || undefined}
            action={
              hasValue ? (
                <button
                  type="button"
                  className="cw-link"
                  onClick={startReplacingKey}
                >
                  Replace
                </button>
              ) : (
                <WhereIsTheKey />
              )
            }
            onPaste={(event) => {
              const image =
                Array.from(event.clipboardData.files ?? []).find((file) =>
                  file.type.startsWith("image/"),
                ) ??
                Array.from(event.clipboardData.items ?? [])
                  .find((item) => item.type.startsWith("image/"))
                  ?.getAsFile();
              if (image) {
                event.preventDefault();
                void scanImage(image);
                return;
              }
              const text = event.clipboardData.getData?.("text/plain");
              if (
                text &&
                (readOnly ||
                  readSetupCode(text, readsAppCodes, authenticatorApps))
              ) {
                event.preventDefault();
                handleAuthenticatorTotpChange(text, "paste");
              }
            }}
            icon={
              <Hint text={qrButtonLabel} side="bottom">
                <button
                  type="button"
                  className="cw-qr"
                  aria-label={qrButtonLabel}
                  disabled={isScanningQrCode}
                  onClick={() => qrCodeInputRef.current?.click()}
                >
                  {isScanningQrCode ? (
                    <ReloadIcon className="animate-spin" />
                  ) : (
                    <QRCodeIcon />
                  )}
                </button>
              </Hint>
            }
          />
          <span aria-live="polite" className="sr-only">
            {code?.text}
          </span>
          <label className="sr-only" htmlFor={uploadId}>
            Upload QR code image
          </label>
          <input
            ref={qrCodeInputRef}
            id={uploadId}
            type="file"
            accept="image/*"
            hidden
            onChange={(event) => {
              const file = event.target.files?.[0];
              event.target.value = "";
              if (file) void scanImage(file);
            }}
          />
          {code?.next &&
            !authenticatorSaveError &&
            !hasAuthenticatorKeyError && <p className="cw-next">{code.next}</p>}
          {hasAuthenticatorKeyError && (
            <div
              role="alert"
              id={authenticatorKeyErrorId}
              className="cw-step cw-error"
            >
              {destructiveAuthenticatorMessages.map((message, index) => (
                <p key={index}>{message}</p>
              ))}
            </div>
          )}
          {enterpriseUpgradeError && (
            <p
              className="cw-step"
              id={enterpriseUpgradeErrorId}
              data-testid="enterprise-authenticator-upgrade"
            >
              <span>{enterpriseUpgradeMessage}</span>{" "}
              <a
                href="https://www.skyvern.com/contact"
                target="_blank"
                rel="noopener noreferrer"
                className="cw-link"
              >
                Contact us
              </a>{" "}
              to enable enterprise authenticator support.
            </p>
          )}
        </>
      )}
      {lockedGate && (
        <p className="cw-step">
          {lockedGate.description}{" "}
          <a
            href={lockedGate.cta.href}
            target="_blank"
            rel="noopener noreferrer"
            className="cw-link"
          >
            {lockedGate.cta.label}
          </a>
        </p>
      )}
      {selectedMethod && !canReplacePasskey && !lockedGate && (
        <div className="cw-wide grid gap-2">
          {selectedMethod.renderFields({
            state:
              additionalTwoFactorStates[selectedMethod.value] ??
              selectedMethod.initialState ??
              {},
            setState: (next) =>
              onAdditionalTwoFactorStateChange?.(selectedMethod.value, next),
            configured: savedTotpType === selectedMethod.value,
            validationErrorId: additionalTwoFactorError
              ? validationErrorId
              : undefined,
          })}
          {additionalTwoFactorError && (
            <p className="cw-step cw-error" id={validationErrorId}>
              {additionalTwoFactorError}
            </p>
          )}
        </div>
      )}
      {(totp_type === "text" || totp_type === "email") && (
        <>
          {hasTotp && (
            <p className="cw-step">
              This login has a setup key, so Skyvern uses its codes instead.
            </p>
          )}
          <div
            className="cw-wide cw-embed"
            role="group"
            aria-label={identifierLabel}
          >
            <label className="cw-label" htmlFor={identifierId}>
              {identifierLabel}
            </label>
            {totp_type === "email" ? (
              <ConnectedEmailAccountPicker
                value={totp_identifier}
                onChange={(value) => updateValues({ totp_identifier: value })}
                renderCustomInput={({ value, onChange: onCustomChange }) => (
                  <input
                    id={identifierId}
                    value={value}
                    onChange={(event) => onCustomChange(event.target.value)}
                  />
                )}
              />
            ) : (
              <TwilioPhoneNumberPicker
                value={totp_identifier || null}
                onChange={(value) =>
                  updateValues({ totp_identifier: value ?? "" })
                }
                renderManualInput={() => (
                  <input
                    id={identifierId}
                    value={totp_identifier}
                    onChange={(event) =>
                      updateValues({ totp_identifier: event.target.value })
                    }
                  />
                )}
              />
            )}
          </div>
          {totp_type === "email" && forwardingEnabled && (
            <div className="cw-step cw-forwarding">
              <CredentialForwardingAddress
                key={credentialId ?? "unsaved"}
                credentialId={credentialId}
                identifier={totp_identifier}
                savedTotpType={savedTotpType}
                onPendingChange={onForwardingActionPendingChange}
                onChange={(identifier) => {
                  if (onForwardingAddressChange)
                    onForwardingAddressChange(identifier);
                  else
                    updateValues({
                      totp_identifier: identifier,
                      totp_type: "email",
                    });
                }}
              />
            </div>
          )}
          <div className="cw-step flex flex-wrap gap-x-4 gap-y-1">
            <a
              className="cw-link"
              href="https://www.skyvern.com/docs/credentials#two-factor-authentication"
              target="_blank"
              rel="noopener noreferrer"
            >
              How codes reach Skyvern
            </a>
            {isCloud && (
              <a
                className="cw-link"
                href="https://www.skyvern.com/contact"
                target="_blank"
                rel="noopener noreferrer"
              >
                Contact us
              </a>
            )}
          </div>
        </>
      )}
    </>
  );
}

export { PasswordCredentialContent, type PasswordCredentialContentValues };
