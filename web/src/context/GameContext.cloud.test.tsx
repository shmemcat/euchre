import { act, render, renderHook, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import { applyAction, legalActions, newGame, type Game } from "@/game/engine";
import { GAME_KEY, readResults } from "@/lib/persistence";
import { GameProvider, useGame } from "./GameContext";
import { SaveConflict, type SavedEntry } from "@/lib/savedGame";
import { useSavedGames } from "@/hooks/useSavedGames";

const mocks = vi.hoisted(() => ({
   user: { id: "alice", name: "Alice" } as { id: string; name: string } | null,
   load: vi.fn(),
   save: vi.fn(),
   list: vi.fn(),
}));
vi.mock("./AuthContext", () => ({
   useAuth: () => ({ user: mocks.user, loading: false }),
}));
vi.mock("./MultiplayerContext", () => ({
   useMultiplayer: () => ({ lobby: null, connected: true, command: vi.fn() }),
}));
vi.mock("@/lib/account", async (original) => ({
   ...(await original<object>()),
   accountApiBase: () => "/api/account",
}));
vi.mock("@/lib/leaderboard", () => ({
   syncLeaderboardResults: vi.fn(async () => {}),
}));
vi.mock("@/lib/savedGame", async (original) => ({
   ...(await original<object>()),
   createSavedGameClient: () => ({
      load: mocks.load,
      save: mocks.save,
      list: mocks.list,
   }),
}));
beforeEach(() => {
   mocks.user = { id: "alice", name: "Alice" };
   mocks.load.mockReset().mockResolvedValue({ game: null, revision: 0 });
   mocks.list.mockReset().mockResolvedValue([]);
   mocks.save
      .mockReset()
      .mockImplementation(
         async (_uid: string, game: Game, revision: number) => ({
            game,
            revision: revision + 1,
         })
      );
});

it("keeps the selected game when the server refuses a new game at the limit", async () => {
   const existing = newGame("easy", "Alice");
   mocks.load.mockResolvedValue({ game: existing, revision: 3 });
   const { result } = renderHook(useGame, { wrapper: GameProvider });
   await waitFor(() => expect(result.current.game?.id).toBe(existing.id));
   mocks.save.mockRejectedValue(
      new Error(
         "You have 20 games in progress. Finish or concede one to make room."
      )
   );
   await act(async () => {
      await expect(result.current.start("easy", "Alice")).rejects.toThrow(
         "20 games in progress"
      );
   });
   expect(result.current.game?.id).toBe(existing.id);
   expect(result.current.saved).toBe(true);
});

it("restores an account's bot game on a fresh browser without uploading a blank or stale state", async () => {
   const game = newGame("medium", "Alice");
   mocks.load.mockResolvedValue({ game, revision: 7 });
   const { result } = renderHook(useGame, { wrapper: GameProvider });
   expect(result.current.loading).toBe(true);
   await waitFor(() => expect(result.current.game?.id).toBe(game.id));
   expect(mocks.save).not.toHaveBeenCalled();
   act(() => result.current.act(legalActions(game)[0]));
   await waitFor(() =>
      expect(mocks.save).toHaveBeenCalledWith("alice", expect.anything(), 7)
   );
   await waitFor(() => expect(result.current.saved).toBe(true));
});

it("opens the selected older game and concedes another save without replacing the selected game", async () => {
   const older = newGame("easy", "Alice"),
      newer = newGame("medium", "Alice");
   mocks.load.mockImplementation(async (_owner: string, id?: string) => ({
      game: id === older.id ? older : newer,
      revision: id === older.id ? 3 : 8,
   }));
   const { result } = renderHook(useGame, { wrapper: GameProvider });
   await waitFor(() => expect(result.current.game?.id).toBe(newer.id));
   await act(async () => result.current.resumeSaved(older.id));
   expect(result.current.game?.id).toBe(older.id);
   expect(mocks.load).toHaveBeenLastCalledWith("alice", older.id);
   await act(async () => result.current.concedeSaved(newer.id));
   expect(mocks.save).toHaveBeenLastCalledWith(
      "alice",
      expect.objectContaining({ id: newer.id, conceded: true }),
      8
   );
   expect(result.current.game?.id).toBe(older.id);
   expect(result.current.game?.conceded).toBe(false);
   expect(readResults("alice")).toHaveLength(1);
   act(() => result.current.act(legalActions(older)[0]));
   await waitFor(() =>
      expect(mocks.save).toHaveBeenLastCalledWith(
         "alice",
         expect.objectContaining({ id: older.id }),
         3
      )
   );
});

it("imports an existing save only for its recorded owner and removes the legacy copy after acknowledgement", async () => {
   const game = newGame("easy", "Alice");
   localStorage.setItem(GAME_KEY, JSON.stringify(game));
   localStorage.setItem(
      "euchre.game-owner.v1",
      JSON.stringify({ gameId: game.id, userId: "alice" })
   );
   const { result, unmount } = renderHook(useGame, { wrapper: GameProvider });
   await waitFor(() =>
      expect(mocks.save).toHaveBeenCalledWith("alice", game, 0)
   );
   await waitFor(() => expect(result.current.saved).toBe(true));
   expect(localStorage.getItem(GAME_KEY)).toBeNull();
   unmount();
   mocks.user = { id: "bob", name: "Bob" };
   mocks.save.mockClear();
   const other = renderHook(useGame, { wrapper: GameProvider });
   await waitFor(() => expect(other.result.current.loading).toBe(false));
   expect(other.result.current.game).toBeNull();
   expect(mocks.save).not.toHaveBeenCalled();
});

it("serializes saves and uses the acknowledged revision for the next move", async () => {
   let acknowledge: (value: {
      game: Game;
      revision: number;
   }) => void = () => {};
   mocks.save
      .mockImplementationOnce(async (_uid: string, game: Game) => ({
         game,
         revision: 1,
      }))
      .mockImplementationOnce(
         () =>
            new Promise((resolve) => {
               acknowledge = resolve;
            })
      );
   const { result } = renderHook(useGame, { wrapper: GameProvider });
   await waitFor(() => expect(result.current.loading).toBe(false));
   await act(async () => result.current.start("easy", "Alice"));
   const first = result.current.game!;
   act(() => result.current.act(legalActions(first)[0]));
   expect(mocks.save).toHaveBeenCalledTimes(2);
   expect(() => act(() => result.current.start("hard", "Alice"))).toThrow(
      "finish saving"
   );
   await act(async () => acknowledge({ game: first, revision: 1 }));
   await waitFor(() => expect(result.current.saved).toBe(true));
   expect(mocks.save.mock.calls[1][2]).toBe(1);
   await waitFor(() => expect(result.current.saved).toBe(true));
});

it("loads newer progress after a conflict and does not record the rejected concession", async () => {
   const game = newGame("easy", "Alice");
   const newer = applyAction(game, legalActions(game)[0]);
   mocks.load.mockResolvedValue({ game, revision: 1 });
   mocks.save.mockRejectedValue(
      new SaveConflict(
         { game: newer, revision: 2 },
         "Another device saved newer progress."
      )
   );
   const { result } = renderHook(useGame, { wrapper: GameProvider });
   await waitFor(() => expect(result.current.game?.id).toBe(game.id));
   act(() => result.current.concedeGame());
   await waitFor(() =>
      expect(result.current.error).toContain("newer progress")
   );
   expect(result.current.game?.phase).toBe(newer.phase);
   expect(result.current.game?.conceded).toBe(false);
   expect(readResults("alice")).toEqual([]);
});

it("retries an offline save after reconnecting and recovers an unacknowledged save after reload", async () => {
   const first = renderHook(useGame, { wrapper: GameProvider });
   await waitFor(() => expect(first.result.current.loading).toBe(false));
   await act(async () => first.result.current.start("easy", "Alice"));
   mocks.save.mockRejectedValue(new Error("Offline"));
   act(() =>
      first.result.current.act(legalActions(first.result.current.game!)[0])
   );
   const game = first.result.current.game!;
   await waitFor(() => expect(first.result.current.error).toBe("Offline"));
   expect(first.result.current.saved).toBe(false);
   first.unmount();
   mocks.save.mockResolvedValue({ game, revision: 1 });
   const recovered = renderHook(useGame, { wrapper: GameProvider });
   await waitFor(() => expect(recovered.result.current.game?.id).toBe(game.id));
   await waitFor(() => expect(recovered.result.current.saved).toBe(true));
   expect(mocks.save).toHaveBeenLastCalledWith("alice", game, 1);
});

it("ignores an old account's late responses and never exposes its cached game after sign-out", async () => {
   let resolveAlice: (value: {
      game: Game;
      revision: number;
   }) => void = () => {};
   const alice = newGame("easy", "Alice"),
      bob = newGame("medium", "Bob");
   mocks.load
      .mockImplementationOnce(
         () =>
            new Promise((resolve) => {
               resolveAlice = resolve;
            })
      )
      .mockResolvedValue({ game: bob, revision: 2 });
   const { result, rerender } = renderHook(useGame, { wrapper: GameProvider });
   mocks.user = { id: "bob", name: "Bob" };
   rerender();
   await waitFor(() => expect(result.current.game?.id).toBe(bob.id));
   await act(async () => resolveAlice({ game: alice, revision: 1 }));
   expect(result.current.game?.id).toBe(bob.id);
   mocks.user = null;
   rerender();
   expect(result.current.game).toBeNull();
   expect(localStorage.getItem(GAME_KEY)).toBeNull();
   expect(localStorage.getItem("euchre.guest-games.v1") ?? "").not.toContain(
      bob.id
   );
});

it("keeps pending offline progress when the first load fails and retries it on reconnect", async () => {
   const game = newGame("easy", "Alice");
   localStorage.setItem(
      "euchre.saved-game.v1:alice",
      JSON.stringify({ game, revision: 3, pending: true })
   );
   mocks.load
      .mockRejectedValueOnce(new Error("Offline"))
      .mockResolvedValue({ game: null, revision: 0 });
   const { result } = renderHook(useGame, { wrapper: GameProvider });
   await waitFor(() => expect(result.current.error).toBe("Offline"));
   expect(result.current.game?.id).toBe(game.id);
   act(() => window.dispatchEvent(new Event("online")));
   await waitFor(() =>
      expect(mocks.save).toHaveBeenCalledWith("alice", game, 3)
   );
   await waitFor(() => expect(result.current.saved).toBe(true));
});

it("preserves revisions and game reference across focus refresh and avoids stale load rollback", async () => {
   const initial = newGame("easy", "Alice");
   localStorage.setItem(
      "euchre.saved-game.v1:alice",
      JSON.stringify({ game: initial, revision: 1, pending: false })
   );
   mocks.load.mockResolvedValueOnce({ game: initial, revision: 1 });
   const { result } = renderHook(useGame, { wrapper: GameProvider });
   await waitFor(() => expect(result.current.game?.id).toBe(initial.id));

   // Commit two moves so live revision advances to 3 (ahead of mount-time cached.revision = 1).
   act(() => result.current.act(legalActions(result.current.game!)[0]));
   await waitFor(() => expect(result.current.saved).toBe(true));
   act(() => result.current.act(legalActions(result.current.game!)[0]));
   await waitFor(() => expect(result.current.saved).toBe(true));
   expect(mocks.save).toHaveBeenLastCalledWith("alice", expect.anything(), 2);

   const settledRef = result.current.game!;
   // Focus refresh returning identical state at revision 3 preserves object reference.
   mocks.load.mockResolvedValueOnce({
      game: structuredClone(settledRef),
      revision: 3,
   });
   act(() => window.dispatchEvent(new Event("focus")));
   await waitFor(() => expect(mocks.load).toHaveBeenCalledTimes(2));
   expect(result.current.game).toBe(settledRef);

   // A slow focus load must not overwrite revision with mount-time cached.revision (1)
   // or roll back a move made while load() is in flight.
   let resolveSlowLoad: (value: { game: Game; revision: number }) => void =
      () => {};
   mocks.load.mockImplementationOnce(
      () =>
         new Promise((resolve) => {
            resolveSlowLoad = resolve;
         })
   );
   act(() => window.dispatchEvent(new Event("focus")));
   const beforeMove = result.current.game!;
   act(() => result.current.act(legalActions(beforeMove)[0]));
   const afterMove = result.current.game!;
   // flush() waits while reading is in progress.
   expect(mocks.save).toHaveBeenCalledTimes(2);
   await act(async () =>
      resolveSlowLoad({ game: structuredClone(beforeMove), revision: 3 })
   );
   await waitFor(() => expect(mocks.save).toHaveBeenCalledTimes(3));
   expect(mocks.save).toHaveBeenLastCalledWith("alice", afterMove, 3);
   expect(result.current.game).toEqual(afterMove);
});

it("clears legacy guest GAME_KEY when conceding another saved guest game", async () => {
   mocks.user = null;
   const first = newGame("easy", "You");
   const second = newGame("medium", "You");
   localStorage.setItem(GAME_KEY, JSON.stringify(first));
   localStorage.setItem(
      "euchre.game-owner.v1",
      JSON.stringify({ gameId: first.id, userId: null })
   );
   localStorage.setItem(
      "euchre.guest-games.v1",
      JSON.stringify({ [first.id]: first, [second.id]: second })
   );
   const { result } = renderHook(useGame, { wrapper: GameProvider });
   await waitFor(() => expect(result.current.loading).toBe(false));
   // Switch active game to second, then concede first.
   await act(async () => result.current.resumeSaved(second.id));
   expect(result.current.game?.id).toBe(second.id);
   // Simulate another tab having written first into legacy GAME_KEY.
   localStorage.setItem(GAME_KEY, JSON.stringify(first));
   localStorage.setItem(
      "euchre.game-owner.v1",
      JSON.stringify({ gameId: first.id, userId: null })
   );
   await act(async () => result.current.concedeSaved(first.id));
   expect(localStorage.getItem(GAME_KEY)).toBeNull();
   expect(localStorage.getItem("euchre.game-owner.v1")).toBeNull();
   expect(
      JSON.parse(localStorage.getItem("euchre.guest-games.v1") || "{}")
   ).not.toHaveProperty(first.id);
});

it("dispatches euchre:saved-games when flush completes so /play removes a conceded solo game", async () => {
   const game = newGame("easy", "Alice");
   let serverEntries: SavedEntry[] = [
      {
         id: game.id,
         mode: "bot",
         difficulty: game.difficulty,
         hand: game.handNumber,
         scores: game.scores,
      },
   ];
   let resolveConcedeSave: (value: { game: Game; revision: number }) => void =
      () => {};
   mocks.load.mockResolvedValue({ game, revision: 1 });
   mocks.list.mockImplementation(async () => [...serverEntries]);
   mocks.save.mockImplementationOnce(
      (_uid: string, next: Game) =>
         new Promise((resolve) => {
            resolveConcedeSave = (value) => {
               if (next.phase === "game_over") serverEntries = [];
               resolve(value);
            };
         })
   );

   const onSavedGames = vi.fn();
   window.addEventListener("euchre:saved-games", onSavedGames);
   try {
      let currentGameApi: ReturnType<typeof useGame> | null = null;
      let currentSavedApi: ReturnType<typeof useSavedGames> | null = null;
      function GameReader() {
         currentGameApi = useGame();
         return null;
      }
      function PlayList() {
         currentSavedApi = useSavedGames();
         return null;
      }
      const view = render(
         <GameProvider>
            <GameReader />
         </GameProvider>
      );
      await waitFor(() => expect(currentGameApi?.game?.id).toBe(game.id));

      // Concede from /game/single-play and immediately navigate to /play before PUT commits.
      act(() => {
         currentGameApi!.concedeGame();
         view.rerender(
            <GameProvider>
               <GameReader />
               <PlayList />
            </GameProvider>
         );
      });

      // /play's initial GET /saved-games sees the stale in-progress entry while PUT is still in flight.
      await waitFor(() => expect(currentSavedApi?.games).toHaveLength(1));
      expect(mocks.list).toHaveBeenCalledTimes(1);
      expect(onSavedGames).not.toHaveBeenCalled();

      // When flush() completes the concede PUT, euchre:saved-games fires and /play drops the stale card.
      await act(async () =>
         resolveConcedeSave({ game: currentGameApi!.game!, revision: 2 })
      );
      await waitFor(() => expect(currentSavedApi?.games).toHaveLength(0));
      expect(onSavedGames).toHaveBeenCalledTimes(1);
      expect(mocks.list).toHaveBeenCalledTimes(2);
   } finally {
      window.removeEventListener("euchre:saved-games", onSavedGames);
   }
});

it("dispatches euchre:saved-games when flush resolves a SaveConflict so /play refreshes", async () => {
   const game = newGame("easy", "Alice");
   const finished: Game = { ...game, phase: "game_over", conceded: true };
   let serverEntries: SavedEntry[] = [
      {
         id: game.id,
         mode: "bot",
         difficulty: game.difficulty,
         hand: game.handNumber,
         scores: game.scores,
      },
   ];
   let rejectConflict: (reason: unknown) => void = () => {};
   mocks.load.mockResolvedValue({ game, revision: 1 });
   mocks.list.mockImplementation(async () => [...serverEntries]);
   mocks.save.mockImplementationOnce(
      () =>
         new Promise((_resolve, reject) => {
            rejectConflict = reject;
         })
   );

   const onSavedGames = vi.fn();
   window.addEventListener("euchre:saved-games", onSavedGames);
   try {
      let currentGameApi: ReturnType<typeof useGame> | null = null;
      let currentSavedApi: ReturnType<typeof useSavedGames> | null = null;
      function GameReader() {
         currentGameApi = useGame();
         return null;
      }
      function PlayList() {
         currentSavedApi = useSavedGames();
         return null;
      }
      const view = render(
         <GameProvider>
            <GameReader />
         </GameProvider>
      );
      await waitFor(() => expect(currentGameApi?.game?.id).toBe(game.id));

      act(() => {
         currentGameApi!.concedeGame();
         view.rerender(
            <GameProvider>
               <GameReader />
               <PlayList />
            </GameProvider>
         );
      });

      await waitFor(() => expect(currentSavedApi?.games).toHaveLength(1));
      expect(mocks.list).toHaveBeenCalledTimes(1);

      serverEntries = [];
      await act(async () =>
         rejectConflict(
            new SaveConflict(
               { game: finished, revision: 2 },
               "This game has already finished or was conceded."
            )
         )
      );
      await waitFor(() => expect(currentSavedApi?.games).toHaveLength(0));
      expect(onSavedGames).toHaveBeenCalledTimes(1);
      expect(mocks.list).toHaveBeenCalledTimes(2);
   } finally {
      window.removeEventListener("euchre:saved-games", onSavedGames);
   }
});

it("does not respawn an externally finished cloud game on /play and reconciles stale selectedId on resume", async () => {
   const game = newGame("easy", "Alice");
   const other = newGame("hard", "Alice");
   const finished: Game = { ...game, phase: "game_over", conceded: true };
   mocks.load.mockResolvedValueOnce({ game, revision: 1 });
   mocks.list.mockResolvedValue([]);

   const onSavedGames = vi.fn();
   window.addEventListener("euchre:saved-games", onSavedGames);
   try {
      let currentGameApi: ReturnType<typeof useGame> | null = null;
      let currentSavedApi: ReturnType<typeof useSavedGames> | null = null;
      function GameReader() {
         currentGameApi = useGame();
         return null;
      }
      function PlayList() {
         currentSavedApi = useSavedGames();
         return null;
      }
      render(
         <GameProvider>
            <GameReader />
            <PlayList />
         </GameProvider>
      );
      await waitFor(() => expect(currentGameApi?.game?.id).toBe(game.id));
      await waitFor(() => expect(currentSavedApi?.checking).toBe(false));
      // Authoritative list() returned [] — stale in-memory game must not appear as a zombie card.
      expect(currentSavedApi?.games).toEqual([]);

      // Attempting to resume a different externally missing game must not overwrite selectedId.
      mocks.load.mockResolvedValueOnce({ game: null, revision: 0 });
      await act(async () => {
         await expect(currentGameApi!.resumeSaved(other.id)).rejects.toThrow(
            "finished or is no longer available"
         );
      });
      expect(currentGameApi?.game?.id).toBe(game.id);
      expect(currentGameApi?.game?.phase).not.toBe("game_over");
      expect(onSavedGames).toHaveBeenCalledTimes(1);

      // Attempting to resume the stale selectedId reconciles GameContext to the finished snapshot.
      mocks.load.mockResolvedValueOnce({ game: finished, revision: 2 });
      await act(async () => {
         await expect(currentGameApi!.resumeSaved(game.id)).rejects.toThrow(
            "finished or is no longer available"
         );
      });
      expect(currentGameApi?.game?.phase).toBe("game_over");
      expect(currentGameApi?.game?.conceded).toBe(true);
      expect(onSavedGames).toHaveBeenCalledTimes(2);
   } finally {
      window.removeEventListener("euchre:saved-games", onSavedGames);
   }
});

it("reconciles stale selectedId when concedeSaved observes an externally finished snapshot or SaveConflict", async () => {
   const first = newGame("easy", "Alice");
   const firstFinished: Game = { ...first, phase: "game_over", conceded: true };
   const second = newGame("medium", "Alice");
   const secondFinished: Game = {
      ...second,
      phase: "game_over",
      conceded: true,
   };
   const third = newGame("hard", "Alice");
   const thirdNewer = applyAction(third, legalActions(third)[0]);

   mocks.load.mockResolvedValueOnce({ game: first, revision: 1 });
   const onSavedGames = vi.fn();
   window.addEventListener("euchre:saved-games", onSavedGames);
   try {
      const { result } = renderHook(useGame, { wrapper: GameProvider });
      await waitFor(() => expect(result.current.game?.id).toBe(first.id));

      // Case 1: load() already sees game_over for selectedId.
      mocks.load.mockResolvedValueOnce({ game: firstFinished, revision: 2 });
      await act(async () => {
         await result.current.concedeSaved(first.id);
      });
      expect(mocks.save).not.toHaveBeenCalled();
      expect(result.current.game?.phase).toBe("game_over");
      expect(result.current.game?.conceded).toBe(true);
      expect(readResults("alice")).toEqual([]);
      expect(onSavedGames).toHaveBeenCalledTimes(1);

      // Case 2: game finishes on another device between load() and save() (SaveConflict with game_over).
      mocks.load.mockResolvedValueOnce({ game: second, revision: 1 });
      await act(async () => {
         await result.current.resumeSaved(second.id);
      });
      expect(result.current.game?.id).toBe(second.id);

      mocks.load.mockResolvedValueOnce({ game: second, revision: 1 });
      mocks.save.mockRejectedValueOnce(
         new SaveConflict(
            { game: secondFinished, revision: 2 },
            "This game has already finished or was conceded."
         )
      );
      await act(async () => {
         await result.current.concedeSaved(second.id);
      });
      expect(result.current.game?.id).toBe(second.id);
      expect(result.current.game?.phase).toBe("game_over");
      expect(result.current.game?.conceded).toBe(true);
      expect(readResults("alice")).toEqual([]);
      expect(onSavedGames).toHaveBeenCalledTimes(2);

      // Case 3: another device saved newer in-progress moves between load() and save() (SaveConflict).
      mocks.load.mockResolvedValueOnce({ game: third, revision: 1 });
      await act(async () => {
         await result.current.resumeSaved(third.id);
      });
      expect(result.current.game?.id).toBe(third.id);

      mocks.load.mockResolvedValueOnce({ game: third, revision: 1 });
      mocks.save.mockRejectedValueOnce(
         new SaveConflict(
            { game: thirdNewer, revision: 2 },
            "Another device saved newer progress."
         )
      );
      await act(async () => {
         await expect(result.current.concedeSaved(third.id)).rejects.toThrow(
            "newer progress"
         );
      });
      expect(result.current.game?.id).toBe(third.id);
      expect(result.current.game?.phase).toBe(thirdNewer.phase);
      expect(result.current.game?.conceded).toBe(false);
      expect(readResults("alice")).toEqual([]);
      expect(onSavedGames).toHaveBeenCalledTimes(3);
   } finally {
      window.removeEventListener("euchre:saved-games", onSavedGames);
   }
});
