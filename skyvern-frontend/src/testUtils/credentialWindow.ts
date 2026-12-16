import { createElement, useState, type ComponentProps } from "react";
import type { AuthenticatorApp } from "@/routes/credentials/authenticatorApps";
import { PasswordCredentialContent } from "@/routes/credentials/PasswordCredentialContent";
import { fireEvent, screen, within } from "@testing-library/react";

Element.prototype.scrollIntoView ??= () => {};
globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};

export const sampleAuthenticatorApp: AuthenticatorApp = {
  id: "sample",
  name: "Sample",
  logo: "sample.svg",
  schemes: ["sampleauth"],
  secretNames: new Set(["samplekey"]),
  step: "“Use a code”",
};

function openMenu(name = "Two Factor Authentication") {
  fireEvent.keyDown(screen.getByRole("combobox", { name }), { key: "Enter" });
  return within(screen.getByRole("listbox"));
}

function chooseMethod(name: string) {
  fireEvent.keyDown(openMenu().getByRole("option", { name }), { key: "Enter" });
}

function LoginFields({
  values: initial,
  onChange,
  ...props
}: ComponentProps<typeof PasswordCredentialContent>) {
  const [values, setValues] = useState(initial);
  return createElement(PasswordCredentialContent, {
    ...props,
    values,
    onChange: (next) => {
      setValues(next);
      onChange(next);
    },
  });
}

export { chooseMethod, openMenu, LoginFields };
