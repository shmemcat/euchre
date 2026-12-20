import {
   createContext,
   useCallback,
   useContext,
   useMemo,
   useState,
   type ReactNode,
} from "react";
import { readStorage, writeStorage } from "@/lib/storage";
import type { HardLevel } from "@/game/ai";
export type Preferences = {
   hardLevel: HardLevel;
   cardStyle: "celestial" | "classic";
};
const DEFAULTS: Preferences = {
   hardLevel: "hard",
   cardStyle: "classic",
};
function loadPreferences(): Preferences {
   const value = readStorage<Partial<Preferences> | null>(
      "euchre.preferences.v1",
      null
   );
   return {
      hardLevel:
         value && ["hard", "harder", "hardest"].includes(value.hardLevel ?? "")
            ? value.hardLevel!
            : "hard",
      cardStyle:
         value?.cardStyle === "celestial" ? "celestial" : DEFAULTS.cardStyle,
   };
}
const Context = createContext<{
   preferences: Preferences;
   update: (value: Partial<Preferences>) => void;
   saved: boolean;
} | null>(null);
export function PreferencesProvider({ children }: { children: ReactNode }) {
   const [preferences, setPreferences] = useState(loadPreferences);
   const [saved, setSaved] = useState(true);
   const update = useCallback((value: Partial<Preferences>) => {
      setPreferences((current) => {
         const next = { ...current, ...value };
         setSaved(writeStorage("euchre.preferences.v1", next));
         return next;
      });
   }, []);
   const value = useMemo(
      () => ({ preferences, update, saved }),
      [preferences, update, saved]
   );
   return <Context.Provider value={value}>{children}</Context.Provider>;
}
export function usePreferences() {
   const value = useContext(Context);
   if (!value) throw new Error("Missing PreferencesProvider");
   return value;
}
