// @vitest-environment jsdom

import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { openMenu } from "./credentialWindow/menuTestUtils";
import {
  CreditCardCredentialContent,
  type CreditCardCredentialValues,
} from "./CreditCardCredentialContent";

const INITIAL_VALUES: CreditCardCredentialValues = {
  cardNumber: "",
  cardExpirationDate: "",
  cardCode: "",
  cardBrand: "",
  cardHolderName: "",
  billingAddressLine1: "",
  billingAddressLine2: "",
  billingCity: "",
  billingState: "",
  billingStateCode: "",
  billingPostalCode: "",
  billingCountry: "",
  billingCountryCode: "",
  billingEmail: "",
  billingPhone: "",
  metadata: [],
};

function Harness({
  onChangeSpy,
}: {
  onChangeSpy: (next: CreditCardCredentialValues) => void;
}) {
  const [values, setValues] =
    useState<CreditCardCredentialValues>(INITIAL_VALUES);

  return (
    <CreditCardCredentialContent
      values={values}
      onChange={(next) => {
        onChangeSpy(next);
        setValues(next);
      }}
    />
  );
}

describe("CreditCardCredentialContent", () => {
  afterEach(() => cleanup());

  it("collects optional metadata key-value rows", () => {
    const onChangeSpy = vi.fn();
    render(<Harness onChangeSpy={onChangeSpy} />);

    expect(screen.queryByLabelText("Metadata key 1")).toBeNull();
    fireEvent.click(screen.getByText("Add metadata"));
    fireEvent.change(screen.getByLabelText("Metadata key 1"), {
      target: { value: "customer_id" },
    });
    fireEvent.change(screen.getByLabelText("Metadata value 1"), {
      target: { value: "cus_123" },
    });
    fireEvent.click(screen.getByText("Add metadata"));
    fireEvent.change(screen.getByLabelText("Metadata key 2"), {
      target: { value: "checkout_profile" },
    });
    fireEvent.change(screen.getByLabelText("Metadata value 2"), {
      target: { value: "default" },
    });

    fireEvent.click(screen.getByText("Add billing details"));
    fireEvent.change(screen.getByLabelText("Address line 1"), {
      target: { value: "Office" },
    });
    fireEvent.keyDown(
      openMenu("Brand").getByRole("option", { name: "Other" }),
      { key: "Enter" },
    );
    const lastCall = onChangeSpy.mock.calls[onChangeSpy.mock.calls.length - 1];
    expect(lastCall?.[0].cardBrand).toBe("Other");
    expect(lastCall?.[0].billingAddressLine1).toBe("Office");
    expect(lastCall?.[0].metadata).toEqual([
      { key: "customer_id", value: "cus_123" },
      { key: "checkout_profile", value: "default" },
    ]);
  });
});
