import { Fragment, useState } from "react";
import {
  Field,
  MenuField,
  MenuOption,
} from "./credentialWindow/CredentialWindow";

type CreditCardMetadataEntry = {
  key: string;
  value: string;
};

export type CreditCardCredentialValues = {
  cardNumber: string;
  cardExpirationDate: string;
  cardCode: string;
  cardBrand: string;
  cardHolderName: string;
  billingAddressLine1: string;
  billingAddressLine2: string;
  billingCity: string;
  billingState: string;
  billingStateCode: string;
  billingPostalCode: string;
  billingCountry: string;
  billingCountryCode: string;
  billingEmail: string;
  billingPhone: string;
  metadata: CreditCardMetadataEntry[];
};

type BillingFieldKey =
  | "billingAddressLine1"
  | "billingAddressLine2"
  | "billingCity"
  | "billingState"
  | "billingStateCode"
  | "billingPostalCode"
  | "billingCountry"
  | "billingCountryCode"
  | "billingEmail"
  | "billingPhone";

type Props = {
  values: CreditCardCredentialValues;
  onChange: (values: CreditCardCredentialValues) => void;
  editMode?: boolean;
  valuesEdited?: boolean;
};

const brandOptions = [
  "Visa",
  "Mastercard",
  "American Express",
  "Discover",
  "JCB",
  "Diners Club",
  "Maestro",
  "UnionPay",
  "RuPay",
  "Other",
];

const billingFields: Array<{
  label: string;
  key: BillingFieldKey;
  autoComplete?: string;
  wide?: boolean;
}> = [
  {
    label: "Address line 1",
    key: "billingAddressLine1",
    autoComplete: "billing address-line1",
    wide: true,
  },
  {
    label: "Address line 2",
    key: "billingAddressLine2",
    autoComplete: "billing address-line2",
    wide: true,
  },
  { label: "City", key: "billingCity", autoComplete: "billing address-level2" },
  {
    label: "State",
    key: "billingState",
    autoComplete: "billing address-level1",
  },
  { label: "State code", key: "billingStateCode" },
  {
    label: "Postal code",
    key: "billingPostalCode",
    autoComplete: "billing postal-code",
  },
  {
    label: "Country",
    key: "billingCountry",
    autoComplete: "billing country-name",
  },
  {
    label: "Country code",
    key: "billingCountryCode",
    autoComplete: "billing country",
  },
  {
    label: "Billing email",
    key: "billingEmail",
    autoComplete: "billing email",
  },
  { label: "Billing phone", key: "billingPhone", autoComplete: "billing tel" },
];

function formatCardNumber(cardNumber: string) {
  // put spaces every 4 digits
  return cardNumber.replace(/(\d{4})(?=\d)/g, "$1 ");
}

function formatCardExpirationDate(cardExpirationDate: string) {
  // put a slash between the month and year
  return cardExpirationDate.replace(/(\d{2})(?=\d)/g, "$1/");
}

function updateMetadataEntry(
  entries: CreditCardMetadataEntry[],
  index: number,
  field: keyof CreditCardMetadataEntry,
  value: string,
) {
  return entries.map((entry, entryIndex) =>
    entryIndex === index ? { ...entry, [field]: value } : entry,
  );
}

export function CreditCardCredentialContent({
  values,
  onChange,
  editMode,
  valuesEdited,
}: Props) {
  const [showBilling, setShowBilling] = useState(false);
  const change = (updates: Partial<CreditCardCredentialValues>) =>
    onChange({ ...values, ...updates });
  const format = (placeholder: string) =>
    editMode ? { saved: placeholder } : { placeholder };
  return (
    <>
      <Field
        wide
        label="Name on card"
        saved={editMode ? "Name on card" : undefined}
        value={values.cardHolderName}
        onChange={(event) => change({ cardHolderName: event.target.value })}
      />
      <Field
        label="Card number"
        value={values.cardNumber}
        onChange={(event) =>
          change({ cardNumber: formatCardNumber(event.target.value) })
        }
        pattern="[0-9]{13,19}"
        maxLength={19}
        autoComplete="cc-number"
        {...format("XXXX XXXX XXXX XXXX")}
      />
      <MenuField
        half
        label="Brand"
        value={values.cardBrand}
        selected={values.cardBrand || "Pick a brand"}
        onChange={(cardBrand) => change({ cardBrand })}
      >
        {brandOptions.map((brand) => (
          <MenuOption key={brand} value={brand} label={brand} />
        ))}
      </MenuField>
      <Field
        label="Expires"
        value={values.cardExpirationDate}
        onChange={(event) =>
          change({
            cardExpirationDate: formatCardExpirationDate(event.target.value),
          })
        }
        pattern="[0-9]{2}/[0-9]{2}"
        maxLength={5}
        {...format("MM/YY")}
      />
      <Field
        label="Security code"
        value={values.cardCode}
        onChange={(event) => change({ cardCode: event.target.value })}
        pattern="[0-9]{3,4}"
        maxLength={4}
        {...format("XXX")}
      />
      {showBilling &&
        billingFields.map(({ key, ...field }) => (
          <Field
            key={key}
            {...field}
            value={values[key]}
            onChange={(event) => change({ [key]: event.target.value })}
          />
        ))}
      {values.metadata.map((entry, index) => (
        <Fragment key={index}>
          <Field
            label="Key"
            aria-label={`Metadata key ${index + 1}`}
            value={entry.key}
            onChange={(event) =>
              change({
                metadata: updateMetadataEntry(
                  values.metadata,
                  index,
                  "key",
                  event.target.value,
                ),
              })
            }
          />
          <Field
            label="Value"
            aria-label={`Metadata value ${index + 1}`}
            value={entry.value}
            onChange={(event) =>
              change({
                metadata: updateMetadataEntry(
                  values.metadata,
                  index,
                  "value",
                  event.target.value,
                ),
              })
            }
            action={
              <button
                type="button"
                className="cw-link"
                onClick={() =>
                  change({
                    metadata: values.metadata.filter((_, i) => i !== index),
                  })
                }
              >
                Remove
              </button>
            }
          />
        </Fragment>
      ))}
      <div className="cw-step flex flex-wrap gap-x-4 gap-y-1">
        {!showBilling && (
          <button
            type="button"
            className="cw-link"
            onClick={() => setShowBilling(true)}
          >
            Add billing details
          </button>
        )}
        <button
          type="button"
          className="cw-link"
          onClick={() =>
            change({ metadata: [...values.metadata, { key: "", value: "" }] })
          }
        >
          Add metadata
        </button>
      </div>
      {editMode && valuesEdited && (
        <p className="cw-step">
          Saving replaces the whole card. Fill in every field again.
        </p>
      )}
    </>
  );
}
