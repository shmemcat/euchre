import { useEffect, useState } from "react";
import { isGame, type Game } from "@/game/engine";
import { useAuth } from "@/context/AuthContext";
import { useGame } from "@/context/GameContext";
import { useMultiplayer } from "@/context/MultiplayerContext";
import { accountApiBase, createAccountClient } from "@/lib/account";
import { gameApiBase } from "@/lib/gameApi";
import { createSavedGameClient, type SavedEntry } from "@/lib/savedGame";
import { readStorage } from "@/lib/storage";
import type { SavedGameCard } from "@/components/InProgressGames";

export function useSavedGames() {
   const { user, loading } = useAuth();
   const single = useGame(),
      multi = useMultiplayer();
   const owner = user?.id ?? "guest";
   const [lookup, setLookup] = useState<{
      owner: string;
      entries: SavedEntry[];
   }>({ owner, entries: [] });
   const [pending, setPending] = useState(true),
      [error, setError] = useState("");
   const [attempt, setAttempt] = useState(0);
   const retry = () => setAttempt((value) => value + 1);
   useEffect(() => {
      const refresh = () => retry();
      window.addEventListener("euchre:saved-games", refresh);
      window.addEventListener("focus", refresh);
      window.addEventListener("online", refresh);
      window.addEventListener("storage", refresh);
      return () => {
         window.removeEventListener("euchre:saved-games", refresh);
         window.removeEventListener("focus", refresh);
         window.removeEventListener("online", refresh);
         window.removeEventListener("storage", refresh);
      };
   }, []);
   useEffect(() => {
      if (loading) return;
      let alive = true;
      setPending(true);
      setError("");
      void (async () => {
         const base = accountApiBase();
         let entries: SavedEntry[] = [];
         let lobbyError = "";
         if (user && base)
            entries = await createSavedGameClient(base).list(user.id);
         else {
            const games = readStorage<Record<string, Game>>(
               "euchre.guest-games.v1",
               {}
            );
            entries = Object.values(games)
               .filter((game) => isGame(game) && game.phase !== "game_over")
               .map((game) => ({
                  id: game.id,
                  mode: "bot",
                  difficulty: game.difficulty,
                  hand: game.handNumber,
                  scores: game.scores,
               }));
            const known = readStorage<
               Record<string, { code: string; token: string }>
            >(`euchre.multiplayer.v1:${owner}:games`, {});
            if (Object.keys(known).length && base) {
               try {
                  const session = await createAccountClient(base).session();
                  const response = await fetch(
                     `${gameApiBase(base)}/saved-lobbies`,
                     {
                        method: "POST",
                        credentials: "include",
                        headers: {
                           "Content-Type": "application/json",
                           "X-CSRF-Token": session.csrf_token,
                        },
                        body: JSON.stringify({
                           memberships: Object.values(known).slice(-100),
                        }),
                     }
                  );
                  const data = await response.json().catch(() => null);
                  if (!response.ok || !Array.isArray(data?.games))
                     throw new Error(
                        typeof data?.error === "string" && data.error
                           ? data.error
                           : "Couldn’t check your saved lobbies."
                     );
                  entries.push(...data.games);
               } catch (e) {
                  lobbyError =
                     e instanceof Error && e.message
                        ? e.message
                        : "Couldn’t check your saved lobbies.";
               }
            }
         }
         if (
            single.game &&
            single.game.phase !== "game_over" &&
            (!(user && base) || !single.saved) &&
            !entries.some((e) => e.id === single.game!.id)
         ) {
            const game = single.game;
            entries.unshift({
               id: game.id,
               mode: "bot",
               difficulty: game.difficulty,
               hand: game.handNumber,
               scores: game.scores,
            });
         }
         if (alive) {
            setLookup({ owner, entries });
            if (lobbyError) setError(lobbyError);
         }
      })()
         .catch((e) => {
            if (alive) setError(e.message);
         })
         .finally(() => {
            if (alive) setPending(false);
         });
      return () => {
         alive = false;
      };
   }, [
      owner,
      loading,
      single.game?.id,
      single.game?.phase,
      single.saved,
      multi.lobby?.revision,
      attempt,
   ]);
   const entries = lookup.owner === owner ? lookup.entries : [];
   const games: SavedGameCard[] = entries.map((entry) => ({
      id: `${entry.mode}:${entry.id}`,
      title:
         entry.mode === "bot"
            ? `Bot game · ${entry.difficulty ?? "Easy"}`
            : `Table ${entry.code}`,
      mode: entry.mode === "bot" ? "Bots" : "Multiplayer",
      progress:
         entry.mode === "bot"
            ? `Hand ${entry.hand} · ${entry.scores?.join("–") ?? "0–0"}`
            : entry.game
            ? `Hand ${entry.game.handNumber} · ${entry.game.scores.join("–")}`
            : "Waiting in the lobby",
      status:
         entry.mode === "bot"
            ? "Ready to resume"
            : entry.lobby?.status === "finished"
            ? "Between games"
            : entry.game &&
              entry.lobby?.seat !== null &&
              (entry.game.phase === "round_complete"
                 ? !entry.game.nextHandReady?.[0]
                 : entry.game.phase !== "trick_complete" &&
                   entry.game.phase !== "game_over" &&
                   entry.game.turn === 0)
            ? "Your turn"
            : "Waiting for players",
      multiplayer: entry.mode === "multiplayer",
      concedeMessage:
         entry.mode === "bot"
            ? "Concede this bot game? Your other games stay saved."
            : "Concede your place at this table? Your other games stay saved.",
   }));
   return {
      games,
      checking: loading || single.loading || pending,
      error,
      retry,
      async resume(id: string) {
         const entry = entries.find((e) => `${e.mode}:${e.id}` === id);
         if (!entry) return null;
         if (entry.mode === "bot") {
            await single.resumeSaved(entry.id);
            return `/game/single-play?game_id=${encodeURIComponent(entry.id)}`;
         }
         await multi.command({
            type: "watch",
            code: entry.code,
            token: entry.token,
         });
         return entry.lobby?.status === "playing" && entry.lobby.seat !== null
            ? `/game/multi-play/${entry.code}`
            : `/game/lobby/${entry.code}`;
      },
      async concede(id: string) {
         const entry = entries.find((e) => `${e.mode}:${e.id}` === id);
         if (!entry) return;
         if (entry.mode === "bot") await single.concedeSaved(entry.id);
         else {
            try {
               await multi.command({
                  type: "watch",
                  code: entry.code,
                  token: entry.token,
               });
               await multi.command({ type: "leave", code: entry.code });
            } finally {
               await multi
                  .command({ type: "unwatch", code: entry.code })
                  .catch(() => {});
            }
         }
         setLookup((old) => ({
            ...old,
            entries: old.entries.filter((e) => e !== entry),
         }));
         retry();
      },
   };
}
