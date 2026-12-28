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
import { useInRouterContext, useLocation } from "react-router-dom";
import { io, type Socket } from "socket.io-client";
import { useAuth } from "./AuthContext";
import { accountApiBase, createAccountClient } from "@/lib/account";
import { readStorage, writeStorage, removeStorage } from "@/lib/storage";
import { resumeOnWake } from "@/lib/socketResume";
import type { Action, Difficulty, Game } from "@/game/engine";

const MULTIPLAYER_ROUTE_RE = /\/game\/(?:lobby|multi-play)\/([^/?#]+)/i;

function isMultiplayerRoute(pathname: string) {
   return MULTIPLAYER_ROUTE_RE.test(pathname);
}

export type SpectatorUser = {
   name: string;
   icon: string;
   you: boolean;
};

export type SpectatorSummary = {
   users: SpectatorUser[];
   guestCount: number;
};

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
   spectators?: SpectatorSummary;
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
   retain?: () => () => void;
   resumeCode: string | null;
} | null>(null);

export function MultiplayerProvider({ children }: { children: ReactNode }) {
   const inRouter = useInRouterContext();
   if (inRouter) {
      return <RoutedMultiplayerProvider>{children}</RoutedMultiplayerProvider>;
   }
   return (
      <MultiplayerProviderInner
         pathname={window.location.pathname}
         inRouter={false}
      >
         {children}
      </MultiplayerProviderInner>
   );
}

function RoutedMultiplayerProvider({ children }: { children: ReactNode }) {
   const { pathname } = useLocation();
   return (
      <MultiplayerProviderInner pathname={pathname} inRouter>
         {children}
      </MultiplayerProviderInner>
   );
}

function MultiplayerProviderInner({
   pathname,
   inRouter,
   children,
}: {
   pathname: string;
   inRouter: boolean;
   children: ReactNode;
}) {
   const { user, loading } = useAuth();
   const key = `euchre.multiplayer.v1:${user?.id ?? "guest"}`;
   const routeNeedsSocket = isMultiplayerRoute(pathname);
   const socket = useRef<Socket | null>(null);
   const socketCleanup = useRef<(() => void) | null>(null);
   const connectWaiters = useRef<
      Set<{ resolve: (client: Socket) => void; reject: (err: Error) => void }>
   >(new Set());
   const active = useRef<{ code: string; token: string } | null>(null);
   const currentLobbyCode = useRef<string | null>(null);
   const storageKey = useRef(key);
   const pathnameRef = useRef(pathname);
   const inRouterRef = useRef(inRouter);
   const routeNeedsSocketRef = useRef(routeNeedsSocket);
   const loadingRef = useRef(loading);
   const retainerCount = useRef(0);
   const inFlightCommands = useRef(0);
   const idleDisconnectTimer = useRef<number>(0);
   const reloadRequired = useRef(false);
   const commandRef = useRef<(data: Command) => Promise<Reply>>(async () => ({
      ok: false,
   }));

   pathnameRef.current = pathname;
   inRouterRef.current = inRouter;
   routeNeedsSocketRef.current = routeNeedsSocket;
   loadingRef.current = loading;

   const [lobby, setLobby] = useState<Lobby | null>(null);
   const [game, setGame] = useState<Game | null>(null);
   const [connected, setConnected] = useState(false);
   const [error, setError] = useState("");
   const [resumeCode, setResumeCode] = useState<string | null>(null);

   const clearIdleTimer = useCallback(() => {
      if (idleDisconnectTimer.current) {
         window.clearTimeout(idleDisconnectTimer.current);
         idleDisconnectTimer.current = 0;
      }
   }, []);

   const shouldStayConnected = useCallback(
      () => routeNeedsSocketRef.current || retainerCount.current > 0,
      []
   );

   const teardownSocket = useCallback(
      (reason?: string) => {
         clearIdleTimer();
         const cleanup = socketCleanup.current;
         socketCleanup.current = null;
         if (cleanup) cleanup();
         const waiters = [...connectWaiters.current];
         connectWaiters.current.clear();
         if (waiters.length) {
            const err = new Error(
               reason || "Connecting to the table. Please try again in a moment."
            );
            waiters.forEach((waiter) => waiter.reject(err));
         }
      },
      [clearIdleTimer]
   );

   const maybeScheduleDisconnect = useCallback(
      (immediate = false) => {
         clearIdleTimer();
         if (shouldStayConnected() || inFlightCommands.current > 0) return;
         if (!socket.current) return;
         if (immediate) {
            teardownSocket();
            return;
         }
         idleDisconnectTimer.current = window.setTimeout(() => {
            idleDisconnectTimer.current = 0;
            if (!shouldStayConnected() && inFlightCommands.current === 0) {
               teardownSocket();
            }
         }, 2000);
      },
      [clearIdleTimer, shouldStayConnected, teardownSocket]
   );

   const ensureSocket = useCallback(() => {
      if (loadingRef.current || reloadRequired.current) return null;
      clearIdleTimer();
      if (socket.current) {
         if (!socket.current.connected && !socket.current.active) {
            socket.current.connect();
         }
         return socket.current;
      }
      const activeKey = storageKey.current;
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
         const currentPath = inRouterRef.current
            ? pathnameRef.current
            : window.location.pathname;
         const match = currentPath.match(MULTIPLAYER_ROUTE_RE);
         if (!match) return null;
         const code = decodeURIComponent(match[1]).trim().toUpperCase();
         const known = readStorage<
            Record<string, { code: string; token: string }>
         >(activeKey + ":games", {});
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
            >(activeKey + ":games", {});
            if (target in known) {
               delete known[target];
               writeStorage(activeKey + ":games", known);
            }
         }
         if (!target || active.current?.code === target) {
            removeStorage(activeKey);
            active.current = null;
            setResumeCode(null);
         }
      };
      client.on("connect", () => {
         if (socket.current !== client) return;
         setConnected(true);
         setError("");
         const waiters = [...connectWaiters.current];
         connectWaiters.current.clear();
         waiters.forEach((waiter) => waiter.resolve(client));
         const membership = routeMembership();
         if (membership)
            void commandRef
               .current({ type: "watch", ...membership })
               .catch((e) => {
                  setError(e.message);
                  // Expired invitations must not trap the player in an old table.
                  if (/not found|expired/.test(e.message))
                     pruneCode(membership.code);
               });
      });
      client.on("disconnect", () => {
         if (socket.current !== client) return;
         setConnected(false);
      });
      const stopWake = resumeOnWake(
         () => {
            if (socket.current !== client || !shouldStayConnected()) return;
            client.disconnect();
            client.connect();
         },
         () => {
            if (socket.current !== client || !shouldStayConnected()) return;
            if (!client.connected) client.connect();
            else {
               const membership = routeMembership();
               if (membership)
                  void commandRef
                     .current({ type: "watch", ...membership })
                     .catch((e) => setError(e.message));
            }
         }
      );
      let retry = 0;
      client.on(
         "connect_error",
         (err: Error & { data?: { code?: string } }) => {
            if (socket.current !== client) return;
            setConnected(false);
            clearTimeout(retry);
            if (err.data?.code === "CLIENT_RELOAD_REQUIRED") {
               reloadRequired.current = true;
               stopWake();
               client.disconnect();
               const message =
                  "This page has been updated. Please reload to reconnect.";
               setError(message);
               const waiters = [...connectWaiters.current];
               connectWaiters.current.clear();
               waiters.forEach((waiter) => waiter.reject(new Error(message)));
               return;
            }
            const message =
               err.data?.code === "SERVER_BUSY"
                  ? err.message ||
                    "The multiplayer service is busy. Please try again in a moment."
                  : "The multiplayer service is unavailable. Reconnecting…";
            setError(message);
            if (import.meta.env.DEV)
               console.warn("Multiplayer connection:", err.message);
            if (!client.active) {
               const waiters = [...connectWaiters.current];
               connectWaiters.current.clear();
               waiters.forEach((waiter) => waiter.reject(new Error(message)));
               if (shouldStayConnected()) {
                  retry = window.setTimeout(() => {
                     if (socket.current === client && shouldStayConnected())
                        client.connect();
                  }, 5000);
               }
            }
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
      socketCleanup.current = () => {
         stopWake();
         clearTimeout(retry);
         if (socket.current === client) socket.current = null;
         client.disconnect();
         setConnected(false);
      };
      client.connect();
      return client;
   }, [clearIdleTimer, shouldStayConnected]);

   const waitForConnected = useCallback(async (): Promise<Socket> => {
      if (reloadRequired.current) {
         throw new Error(
            "This page has been updated. Please reload to reconnect."
         );
      }
      const existing = socket.current;
      if (existing?.connected) return existing;
      const client = ensureSocket();
      if (!client) {
         throw new Error(
            "Connecting to the table. Please try again in a moment."
         );
      }
      if (client.connected) return client;
      return await new Promise<Socket>((resolve, reject) => {
         const timer = window.setTimeout(() => {
            connectWaiters.current.delete(waiter);
            reject(
               new Error(
                  "Connecting to the table. Please try again in a moment."
               )
            );
         }, 10000);
         const waiter = {
            resolve: (readyClient: Socket) => {
               window.clearTimeout(timer);
               resolve(readyClient);
            },
            reject: (err: Error) => {
               window.clearTimeout(timer);
               reject(err);
            },
         };
         connectWaiters.current.add(waiter);
      });
   }, [ensureSocket]);

   const command = useCallback(
      async (data: Command) => {
         const normalizedCode =
            typeof data.code === "string"
               ? data.code.trim().toUpperCase()
               : undefined;
         if (data.type === "unwatch" && !socket.current?.connected) {
            if (
               !normalizedCode ||
               currentLobbyCode.current === normalizedCode ||
               (!currentLobbyCode.current &&
                  active.current?.code === normalizedCode)
            ) {
               currentLobbyCode.current = null;
               setLobby(null);
               setGame(null);
            }
            return { ok: true };
         }
         inFlightCommands.current += 1;
         clearIdleTimer();
         try {
            const current = await waitForConnected();
            const known = readStorage<
               Record<string, { code: string; token: string }>
            >(storageKey.current + ":games", {});
            const membership = normalizedCode
               ? known[normalizedCode] ??
                 (active.current?.code === normalizedCode
                    ? active.current
                    : null)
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
                     {
                        ...request,
                        utcOffsetMinutes: new Date().getTimezoneOffset(),
                     },
                     (err: Error | null, reply: Reply) => {
                        if (err)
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
         } finally {
            inFlightCommands.current -= 1;
            if (inFlightCommands.current === 0 && !shouldStayConnected()) {
               maybeScheduleDisconnect(data.type === "unwatch");
            }
         }
      },
      [
         clearIdleTimer,
         waitForConnected,
         shouldStayConnected,
         maybeScheduleDisconnect,
      ]
   );

   commandRef.current = command;

   const retain = useCallback(() => {
      retainerCount.current += 1;
      clearIdleTimer();
      if (!loadingRef.current) {
         ensureSocket();
      }
      let released = false;
      return () => {
         if (released) return;
         released = true;
         retainerCount.current = Math.max(0, retainerCount.current - 1);
         if (!shouldStayConnected() && inFlightCommands.current === 0) {
            teardownSocket();
         }
      };
   }, [clearIdleTimer, ensureSocket, shouldStayConnected, teardownSocket]);

   useEffect(() => {
      if (loading) return;
      reloadRequired.current = false;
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
      setError("");
      if (shouldStayConnected()) {
         ensureSocket();
      }
      return () => {
         teardownSocket("Your account changed. Please rejoin the table.");
      };
   }, [key, loading, shouldStayConnected, ensureSocket, teardownSocket]);

   useEffect(() => {
      if (loading) return;
      if (routeNeedsSocket) {
         ensureSocket();
      } else if (!shouldStayConnected() && inFlightCommands.current === 0) {
         teardownSocket();
      }
   }, [
      routeNeedsSocket,
      loading,
      ensureSocket,
      shouldStayConnected,
      teardownSocket,
   ]);

   const value = useMemo(
      () => ({ lobby, game, connected, error, command, retain, resumeCode }),
      [lobby, game, connected, error, command, retain, resumeCode]
   );
   return <Context.Provider value={value}>{children}</Context.Provider>;
}

export function useMultiplayer() {
   const context = useContext(Context);
   if (!context) throw new Error("Missing MultiplayerProvider");
   return context;
}
