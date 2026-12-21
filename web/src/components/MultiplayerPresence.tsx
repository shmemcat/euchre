import { useEffect, useRef } from "react";
import { useLocation } from "react-router-dom";
import { useMultiplayer } from "@/context/MultiplayerContext";

function normalizedRouteCode(pathname: string) {
   const raw = pathname.match(/^\/game\/(?:lobby|multi-play)\/([^/]+)/i)?.[1];
   if (!raw) return null;
   let decoded = raw;
   try {
      decoded = decodeURIComponent(raw);
   } catch {
      decoded = raw;
   }
   return decoded.trim().toUpperCase() || null;
}

// Changing between a table's lobby and game keeps its connection. Leaving both
// screens releases presence while retaining the membership needed to resume.
export function MultiplayerPresence() {
   const { pathname } = useLocation();
   const { command } = useMultiplayer();
   const code = normalizedRouteCode(pathname);
   const previous = useRef<string | null>(null);
   useEffect(() => {
      const departed = previous.current;
      previous.current = code;
      if (departed && departed !== code)
         void command({ type: "unwatch", code: departed }).catch(() => {});
   }, [code, command]);
   return null;
}
