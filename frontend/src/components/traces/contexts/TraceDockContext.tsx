import { createContext, useContext } from "react";

export const TraceDockContext = createContext({
  pinned: false,
  setPinned: (_value: boolean) => {},
});
export const useTraceDock = () => useContext(TraceDockContext);
