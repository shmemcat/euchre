import { renderHook, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import { newGame } from "@/game/engine";
import { useSavedGames } from "./useSavedGames";
import type { SavedEntry } from "@/lib/savedGame";

const mocks = vi.hoisted(() => ({
   entries: [] as SavedEntry[],
}));

vi.mock("@/context/AuthContext", () => ({
   useAuth: () => ({ user: { id: "alice", name: "Alice" }, loading: false }),
}));
vi.mock("@/context/GameContext", () => ({
   useGame: () => ({
      game: null,
      loading: false,
      resumeSaved: vi.fn(),
      concedeSaved: vi.fn(),
   }),
}));
vi.mock("@/context/MultiplayerContext", () => ({
   useMultiplayer: () => ({
      lobby: null,
      connected: true,
      command: vi.fn(),
   }),
}));
vi.mock("@/lib/account", () => ({
   accountApiBase: () => "/api/account",
   createAccountClient: () => ({ session: vi.fn() }),
}));
vi.mock("@/lib/savedGame", () => ({
   createSavedGameClient: () => ({
      list: vi.fn(async () => mocks.entries),
   }),
}));

beforeEach(() => {
   mocks.entries = [];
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
