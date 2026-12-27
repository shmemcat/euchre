import { act, renderHook, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import { newGame, type Game } from "@/game/engine";
import { useSavedGames } from "./useSavedGames";
import type { SavedEntry } from "@/lib/savedGame";

const mocks = vi.hoisted(() => ({
   user: { id: "alice", name: "Alice" } as { id: string; name: string } | null,
   game: null as Game | null,
   saved: true,
   entries: [] as SavedEntry[],
   command: vi.fn(),
   connected: true,
   session: vi.fn(),
}));

vi.mock("@/context/AuthContext", () => ({
   useAuth: () => ({ user: mocks.user, loading: false }),
}));
vi.mock("@/context/GameContext", () => ({
   useGame: () => ({
      game: mocks.game,
      saved: mocks.saved,
      loading: false,
      resumeSaved: vi.fn(),
      concedeSaved: vi.fn(),
   }),
}));
vi.mock("@/context/MultiplayerContext", () => ({
   useMultiplayer: () => ({
      lobby: null,
      connected: mocks.connected,
      command: mocks.command,
   }),
}));
vi.mock("@/lib/account", () => ({
   accountApiBase: () => "/api/account",
   createAccountClient: () => ({ session: mocks.session }),
}));
vi.mock("@/lib/savedGame", () => ({
   createSavedGameClient: () => ({
      list: vi.fn(async () => mocks.entries),
   }),
}));

beforeEach(() => {
   mocks.user = { id: "alice", name: "Alice" };
   mocks.game = null;
   mocks.saved = true;
   mocks.entries = [];
   mocks.connected = true;
   mocks.command.mockReset();
   mocks.command.mockResolvedValue({ ok: true });
   mocks.session.mockReset().mockResolvedValue({ csrf_token: "csrf" });
   localStorage.clear();
});

it("uses rotated seat 0 turn and phase checks for multiplayer saved-game status", async () => {
   const base = newGame("hard", "Alice");
   mocks.entries = [
      {
         id: "TURN0",
         mode: "multiplayer",
         code: "TURN0",
         lobby: { status: "playing", seat: 2 },
         game: { ...base, phase: "playing", turn: 0 },
      },
      {
         id: "TURN2",
         mode: "multiplayer",
         code: "TURN2",
         lobby: { status: "playing", seat: 2 },
         game: { ...base, phase: "playing", turn: 2 },
      },
      {
         id: "ROUND_WAIT",
         mode: "multiplayer",
         code: "ROUND_WAIT",
         lobby: { status: "playing", seat: 1 },
         game: {
            ...base,
            phase: "round_complete",
            turn: 0,
            nextHandReady: [false, true, true, true],
         },
      },
      {
         id: "ROUND_READY",
         mode: "multiplayer",
         code: "ROUND_READY",
         lobby: { status: "playing", seat: 1 },
         game: {
            ...base,
            phase: "round_complete",
            turn: 0,
            nextHandReady: [true, false, true, true],
         },
      },
      {
         id: "TRICK_DONE",
         mode: "multiplayer",
         code: "TRICK_DONE",
         lobby: { status: "playing", seat: 3 },
         game: { ...base, phase: "trick_complete", turn: 0 },
      },
      {
         id: "FINISHED",
         mode: "multiplayer",
         code: "FINISHED",
         lobby: { status: "finished", seat: 0 },
         game: { ...base, phase: "game_over", turn: 0 },
      },
   ];

   const { result } = renderHook(useSavedGames);
   await waitFor(() => expect(result.current.games).toHaveLength(6));
   const byCode = Object.fromEntries(
      result.current.games.map((card) => [card.title.replace("Table ", ""), card.status])
   );
   expect(byCode).toEqual({
      TURN0: "Your turn",
      TURN2: "Waiting for players",
      ROUND_WAIT: "Your turn",
      ROUND_READY: "Waiting for players",
      TRICK_DONE: "Waiting for players",
      FINISHED: "Between games",
   });
});

it("unwatches the table after conceding a multiplayer game from saved games", async () => {
   const base = newGame("hard", "Alice");
   mocks.entries = [
      {
         id: "ABCD12",
         mode: "multiplayer",
         code: "ABCD12",
         token: "seat-token",
         lobby: { status: "playing", seat: 0 },
         game: { ...base, phase: "playing", turn: 0 },
      },
   ];
   mocks.command.mockImplementation(async (data: { type: string }) => {
      if (data.type === "leave") mocks.entries = [];
      return { ok: true };
   });

   const { result } = renderHook(useSavedGames);
   await waitFor(() => expect(result.current.games).toHaveLength(1));

   await act(async () => {
      await result.current.concede("multiplayer:ABCD12");
   });

   expect(mocks.command.mock.calls).toEqual([
      [{ type: "watch", code: "ABCD12", token: "seat-token" }],
      [{ type: "leave", code: "ABCD12" }],
      [{ type: "unwatch", code: "ABCD12" }],
   ]);
   await waitFor(() => expect(result.current.games).toHaveLength(0));
});

it("still unwatches the table when leave fails during multiplayer concede", async () => {
   const base = newGame("hard", "Alice");
   mocks.entries = [
      {
         id: "FAIL99",
         mode: "multiplayer",
         code: "FAIL99",
         token: "seat-token",
         lobby: { status: "playing", seat: 0 },
         game: { ...base, phase: "playing", turn: 0 },
      },
   ];
   mocks.command.mockImplementation(async (data: { type: string }) => {
      if (data.type === "leave") throw new Error("Unable to leave table.");
      if (data.type === "unwatch") throw new Error("Ignored cleanup error.");
      return { ok: true };
   });

   const { result } = renderHook(useSavedGames);
   await waitFor(() => expect(result.current.games).toHaveLength(1));

   let caught: unknown;
   await act(async () => {
      try {
         await result.current.concede("multiplayer:FAIL99");
      } catch (error) {
         caught = error;
      }
   });
   expect(caught).toEqual(new Error("Unable to leave table."));

   expect(mocks.command.mock.calls.map(([call]) => call)).toEqual([
      { type: "watch", code: "FAIL99", token: "seat-token" },
      { type: "leave", code: "FAIL99" },
      { type: "unwatch", code: "FAIL99" },
   ]);
   expect(result.current.games).toHaveLength(1);
});

it("does not re-inject a stale saved cloud game omitted by the authoritative server list", async () => {
   const stale = newGame("medium", "Alice");
   mocks.game = stale;
   mocks.saved = true;
   mocks.entries = [];

   const { result } = renderHook(useSavedGames);
   await waitFor(() => expect(result.current.checking).toBe(false));
   expect(result.current.games).toEqual([]);
});

it("still includes an unsaved in-progress cloud game when not yet returned by the server list", async () => {
   const unsaved = newGame("hard", "Alice");
   mocks.game = unsaved;
   mocks.saved = false;
   mocks.entries = [];

   const { result } = renderHook(useSavedGames);
   await waitFor(() => expect(result.current.checking).toBe(false));
   expect(result.current.games).toHaveLength(1);
   expect(result.current.games[0].id).toBe(`bot:${unsaved.id}`);
});

it("includes an in-progress guest game from memory even when not present in storage", async () => {
   const guest = newGame("easy", "You");
   mocks.user = null;
   mocks.game = guest;
   mocks.saved = true;

   const { result } = renderHook(useSavedGames);
   await waitFor(() => expect(result.current.checking).toBe(false));
   expect(result.current.games).toHaveLength(1);
   expect(result.current.games[0].id).toBe(`bot:${guest.id}`);
});

it("keeps multiplayer concede enabled while socket is lazily disconnected", async () => {
   const base = newGame("hard", "Alice");
   mocks.connected = false;
   mocks.entries = [
      {
         id: "LAZY12",
         mode: "multiplayer",
         code: "LAZY12",
         token: "seat-token",
         lobby: { status: "playing", seat: 0 },
         game: { ...base, phase: "playing", turn: 0 },
      },
   ];

   const { result } = renderHook(useSavedGames);
   await waitFor(() => expect(result.current.games).toHaveLength(1));
   expect(result.current.games[0].concedeDisabled).toBeFalsy();
});

it("handles empty or non-JSON /saved-lobbies responses cleanly while preserving local guest bot saves", async () => {
   const guest = newGame("medium", "You");
   mocks.user = null;
   localStorage.setItem(
      "euchre.guest-games.v1",
      JSON.stringify({ [guest.id]: guest })
   );
   localStorage.setItem(
      "euchre.multiplayer.v1:guest:games",
      JSON.stringify({ ABC234: { code: "ABC234", token: "tok" } })
   );
   const fetchSpy = vi
      .spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(new Response("", { status: 502 }))
      .mockResolvedValueOnce(
         new Response(JSON.stringify({ ok: true }), { status: 200 })
      );

   try {
      const { result } = renderHook(useSavedGames);
      await waitFor(() => expect(result.current.checking).toBe(false));
      expect(result.current.error).toBe("Couldn’t check your saved lobbies.");
      expect(result.current.games.map((g) => g.id)).toEqual([
         `bot:${guest.id}`,
      ]);

      act(() => result.current.retry());
      await waitFor(() => expect(fetchSpy).toHaveBeenCalledTimes(2));
      await waitFor(() => expect(result.current.checking).toBe(false));
      expect(result.current.error).toBe("Couldn’t check your saved lobbies.");
      expect(result.current.games.map((g) => g.id)).toEqual([
         `bot:${guest.id}`,
      ]);
   } finally {
      fetchSpy.mockRestore();
   }
});
