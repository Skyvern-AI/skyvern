import { create } from "zustand";

type ConnectedAccount = {
  openId: string | null;
  // The card on the screen. The one of `openId` can still wait behind a dialog.
  shownId: string | null;
  latestId: string | null;
  // The name that the card saves when it closes.
  saving?: Promise<unknown>;
  open: (id: string) => void;
  close: () => void;
};

export const useConnectedAccountStore = create<ConnectedAccount>((set) => ({
  openId: null,
  shownId: null,
  latestId: null,
  open: (id) => set({ openId: id, latestId: id }),
  close: () => set({ openId: null, shownId: null }),
}));
