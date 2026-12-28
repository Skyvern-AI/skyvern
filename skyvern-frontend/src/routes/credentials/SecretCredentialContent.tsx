import { Field } from "./credentialWindow/CredentialWindow";

type SecretValues = { secretLabel: string; secretValue: string };

export function SecretCredentialContent({
  values,
  onChange,
  editMode,
  valuesEdited,
}: {
  values: SecretValues;
  onChange: (values: SecretValues) => void;
  editMode: boolean;
  valuesEdited: boolean;
}) {
  return (
    <>
      <Field
        wide
        label="Secret"
        type="password"
        value={values.secretValue}
        placeholder={valuesEdited ? "Type the secret again" : undefined}
        saved={editMode ? "Type a new secret" : undefined}
        eyeLabel="Toggle secret visibility"
        help="Use it in HTTP Request blocks as {{ credential_name.secret_value }}"
        onChange={(event) =>
          onChange({ ...values, secretValue: event.target.value })
        }
      />
      <Field
        wide
        label="Label (optional)"
        placeholder="For example, API key"
        value={values.secretLabel}
        onChange={(event) =>
          onChange({ ...values, secretLabel: event.target.value })
        }
      />
    </>
  );
}
