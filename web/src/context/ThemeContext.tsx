import {
   createContext,
   useCallback,
   useContext,
   useEffect,
   useMemo,
   useState,
   type ReactNode,
} from "react";
import { readStorage, writeStorage } from "@/lib/storage";
const Context = createContext<{
   resolvedTheme: "light" | "dark";
   toggle: () => void;
} | null>(null);
export function ThemeProvider({ children }: { children: ReactNode }) {
   const [theme, setTheme] = useState<"light" | "dark">(() => {
      const stored = readStorage<unknown>("cards.theme.v1", "");
      return stored === "light" || stored === "dark"
         ? stored
         : window.matchMedia("(prefers-color-scheme: dark)").matches
         ? "dark"
         : "light";
   });
   useEffect(() => {
      document.documentElement.dataset.theme = theme;
      document
         .querySelector('meta[name="theme-color"]')
         ?.setAttribute("content", theme === "dark" ? "#111a27" : "#d5dfec");
   }, [theme]);
   const toggle = useCallback(() => {
      setTheme((current) => {
         const next = current === "light" ? "dark" : "light";
         writeStorage("cards.theme.v1", next);
         return next;
      });
   }, []);
   const value = useMemo(
      () => ({ resolvedTheme: theme, toggle }),
      [theme, toggle]
   );
   return <Context.Provider value={value}>{children}</Context.Provider>;
}
export function useTheme() {
   const value = useContext(Context);
   if (!value) throw new Error("Missing ThemeProvider");
   return value;
}
