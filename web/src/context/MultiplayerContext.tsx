import {
   createContext,
   useCallback,
   useContext,
   useEffect,
   useMemo,
   useRef,
   useState,
   type ReactNode,
} from "react";
import { io, type Socket } from "socket.io-client";
import { useAuth } from "./AuthContext";
import { accountApiBase, createAccountClient } from "@/lib/account";
import { readStorage, writeStorage, removeStorage } from "@/lib/storage";
import { resumeOnWake } from "@/lib/socketResume";
import type { Action, Difficulty, Game } from "@/game/engine";

export type Lobby = {
   code: string;
   status: "waiting" | "playing" | "finished" | "closed";
   closedReason?: "one_player" | "empty" | null;
   seats: {
      index: number;
      status: "empty" | "ai" | "human";
      name: string;
      icon: string;
      mine: boolean;
      host: boolean;
      connected: boolean;
   }[];
   seat: number | null;
   isMember: boolean;
   memberName: string;
   needsName: boolean;
   unseated: {
      name: string;
      mine: boolean;
      host: boolean;
      connected: boolean;
      reserved: boolean;
   }[];
   isHost: boolean;
   revision: number;
   actionToken?: string | null;
   gameId: string | null;
   teams: { name: string; named: boolean; canName: boolean }[];
   difficulty: Difficulty;
   defaultDifficulty?: "hard" | "harder" | "hardest";
   idleWarning?: boolean;
   removedReason?: "idle" | "disconnected" | null;
};
type Reply = { ok: boolean; error?: string; code?: string; token?: string };
type Command = {
   type: string;
   code?: string;
   token?: string;
   name?: string;
   seat?: number;
   difficulty?: Difficulty;
   action?: Action;
   revision?: number;
   actionToken?: string;
   gameId?: string;
   handNumber?: number;
};
const Context = createContext<{
   lobby: Lobby | null;
   game: Game | null;
   connected: boolean;
   error: string;
   command: (data: Command) => Promise<Reply>;
   resumeCode: string | null;
} | null>(null);

export function MultiplayerProvider({ children }: { children: ReactNode }) {
   const { user, loading } = useAuth();
   const key = `euchre.multiplayer.v1:${user?.id ?? "guest"}`;
   const socket = useRef<Socket | null>(null);
   const active = useRef<{ code: string; token: string } | null>(null);
   const currentLobbyCode = useRef<string | null>(null);
   const storageKey = useRef(key);
   const [lobby, setLobby] = useState<Lobby | null>(null);
   const [game, setGame] = useState<Game | null>(null);
   const [connected, setConnected] = useState(false);
   const [error, setError] = useState("");
   const [resumeCode, setResumeCode] = useState<string | null>(null);

   const command = useCallback(async (data: Command) => {
      const current = socket.current;
      if (!current?.connected)
         throw new Error(
            "Connecting to the table. Please try again in a moment."
         );
      const normalizedCode =
         typeof data.code === "string"
            ? data.code.trim().toUpperCase()
            : undefined;
      const known = readStorage<
         Record<string, { code: string; token: string }>
      >(storageKey.current + ":games", {});
      const membership = normalizedCode
         ? known[normalizedCode] ??
           (active.current?.code === normalizedCode ? active.current : null)
         : active.current;
      const request =
         data.type === "watch" &&
         membership &&
         membership.code === normalizedCode
            ? {
                 ...data,
                 code: normalizedCode,
                 token: data.token ?? membership.token,
              }
            : normalizedCode !== undefined
            ? { ...data, code: normalizedCode }
            : data;
      const reply = await new Promise<Reply>((resolve, reject) => {
         current
            .timeout(10000)
            .emit(
               "command",
               { ...request, utcOffsetMinutes: new Date().getTimezoneOffset() },
               (error: Error | null, reply: Reply) => {
                  if (error)
                     reject(
                        new Error(
                           "The table didn’t respond. Reconnect before trying again."
                        )
                     );
                  else resolve(reply);
               }
            );
      });
      if (socket.current !== current)
         throw new Error("Your account changed. Please rejoin the table.");
      if (!reply?.ok)
         throw new Error(reply?.error || "Unable to update the table.");
      if (reply.code && reply.token) {
         active.current = { code: reply.code, token: reply.token };
         writeStorage(storageKey.current, active.current);
         writeStorage(storageKey.current + ":games", {
            ...known,
            [reply.code]: active.current,
         });
         setResumeCode(reply.code);
      }
      if (data.type === "leave" || data.type === "close") {
         const departed = normalizedCode || active.current?.code;
         if (departed) delete known[departed];
         writeStorage(storageKey.current + ":games", known);
         removeStorage(storageKey.current);
         active.current = null;
         setResumeCode(null);
      }
      if (
         data.type === "unwatch" &&
         (!normalizedCode ||
            currentLobbyCode.current === normalizedCode ||
            (!currentLobbyCode.current &&
               active.current?.code === normalizedCode))
      ) {
         currentLobbyCode.current = null;
         setLobby(null);
         setGame(null);
      }
      setError("");
      window.dispatchEvent(new Event("euchre:saved-games"));
      return reply;
   }, []);

   useEffect(() => {
      if (loading) return;
      storageKey.current = key;
      active.current = readStorage<{ code: string; token: string } | null>(
         key,
         null
      );
      setResumeCode(active.current?.code ?? null);
      if (active.current) {
         const known = readStorage<
            Record<string, { code: string; token: string }>
         >(key + ":games", {});
         writeStorage(key + ":games", {
            ...known,
            [active.current.code]: active.current,
         });
      }
      currentLobbyCode.current = null;
      setLobby(null);
      setGame(null);
      const client = io("/euchre", {
         path: "/euchre/socket.io",
         autoConnect: false,
         withCredentials: true,
         auth: async (callback) => {
            try {
               const session = await createAccountClient(
                  accountApiBase() || "/api/account"
               ).session();
               callback({ csrf: session.csrf_token });
            } catch {
               callback({});
            }
         },
      });
      socket.current = client;
      const routeMembership = () => {
         const match = window.location.pathname.match(
            /\/game\/(?:lobby|multi-play)\/([^/?#]+)/i
         );
         if (!match) return null;
         const code = decodeURIComponent(match[1]).trim().toUpperCase();
         const known = readStorage<
            Record<string, { code: string; token: string }>
         >(key + ":games", {});
         return (
            known[code] ??
            (active.current?.code === code ? active.current : null)
         );
      };
      const pruneCode = (code?: string | null) => {
         const target = code?.trim().toUpperCase();
         if (target) {
            const known = readStorage<
               Record<string, { code: string; token: string }>
            >(key + ":games", {});
            if (target in known) {
               delete known[target];
               writeStorage(key + ":games", known);
            }
         }
         if (!target || active.current?.code === target) {
            removeStorage(key);
            active.current = null;
            setResumeCode(null);
         }
      };
      client.on("connect", () => {
         setConnected(true);
         setError("");
         const membership = routeMembership();
         if (membership)
            void command({ type: "watch", ...membership }).catch((e) => {
               setError(e.message);
               // Expired invitations must not trap the player in an old table.
               if (/not found|expired/.test(e.message))
                  pruneCode(membership.code);
            });
      });
      client.on("disconnect", () => setConnected(false));
      const stopWake = resumeOnWake(
         () => {
            client.disconnect();
            client.connect();
         },
         () => {
            if (!client.connected) client.connect();
            else {
               const membership = routeMembership();
               if (membership)
                  void command({ type: "watch", ...membership }).catch((e) =>
                     setError(e.message)
                  );
            }
         }
      );
      let retry = 0;
      client.on(
         "connect_error",
         (error: Error & { data?: { code?: string } }) => {
            setConnected(false);
            clearTimeout(retry);
            if (error.data?.code === "CLIENT_RELOAD_REQUIRED") {
               stopWake();
               client.disconnect();
               setError(
                  "This page has been updated. Please reload to reconnect."
               );
               return;
            }
            setError("The multiplayer service is unavailable. Reconnecting…");
            if (import.meta.env.DEV)
               console.warn("Multiplayer connection:", error.message);
            if (!client.active)
               retry = window.setTimeout(() => client.connect(), 5000);
         }
      );
      client.on("state", (state: { lobby: Lobby; game: Game | null }) => {
         if (socket.current !== client) return;
         currentLobbyCode.current =
            state.lobby?.code?.trim().toUpperCase() ?? null;
         setLobby(state.lobby);
         setGame(state.game);
         if (state.lobby.status === "closed") pruneCode(state.lobby.code);
      });
      client.connect();
      return () => {
         stopWake();
         clearTimeout(retry);
         socket.current = null;
         client.disconnect();
         setConnected(false);
      };
   }, [key, command, loading]);
   const value = useMemo(
      () => ({ lobby, game, connected, error, command, resumeCode }),
      [lobby, game, connected, error, command, resumeCode]
   );
   return <Context.Provider value={value}>{children}</Context.Provider>;
}

export function useMultiplayer() {
   const context = useContext(Context);
   if (!context) throw new Error("Missing MultiplayerProvider");
   return context;
}
