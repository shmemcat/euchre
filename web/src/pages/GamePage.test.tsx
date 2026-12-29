import { readFileSync } from "node:fs";
import path from "node:path";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { HelmetProvider } from "react-helmet-async";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { PreferencesProvider } from "@/context/PreferencesContext";
import { TurnSoundProvider } from "@/context/TurnSoundContext";
import { useGame } from "@/context/GameContext";
import { useAuth } from "@/context/AuthContext";
import {
   applyAction,
   cardName,
   legalActions,
   newGame,
   seatName,
   suitOf,
   type Action,
   type Game,
} from "@/game/engine";
import GamePage, { type OnlineGame } from "./GamePage";
import cardStyles from "@/styles/card.module.css";
import { GOING_ALONE_NOTICE_MS, OPENING_DEAL_MS } from "@/hooks/useOpeningSequence";

vi.mock("@/context/GameContext", () => ({ useGame: vi.fn() }));
vi.mock("@/context/AuthContext", () => ({ useAuth: vi.fn() }));
vi.mock("@/components/Navbar", () => ({
   Navbar: () => <nav aria-label="Main navigation" />,
}));
const sound = vi.hoisted(() => ({ play: vi.fn() }));
vi.mock("@/context/SoundContext", () => ({ useSound: () => sound }));
const turnSoundPlay = vi.hoisted(() => vi.fn());
vi.mock("@/lib/turnSound", async (original) => ({
   ...(await original<typeof import("@/lib/turnSound")>()),
   createTurnSoundPlayer: () => ({
      play: turnSoundPlay,
      stop: vi.fn(),
      setVolume: vi.fn(),
   }),
}));

const takeAction = vi.fn();
const concedeGame = vi.fn();
let accountUser: ReturnType<typeof useAuth>["user"] = null;
const workers: TestWorker[] = [];
class TestWorker {
   onmessage: ((event: { data: { action: Action } }) => void) | null = null;
   postMessage = vi.fn();
   terminate = vi.fn();
   constructor() {
      workers.push(this);
   }
}

function fixture(overrides: Partial<Game> = {}): Game {
   return {
      ...newGame("easy", "You"),
      dealer: 3,
      turn: 0,
      upCard: "As",
      passes: 1,
      ...overrides,
   };
}

function board(game: Game, online?: Omit<OnlineGame, "game">) {
   const setGame = (next: Game) =>
      vi.mocked(useGame).mockReturnValue({
         game: next,
         act: takeAction,
         saved: true,
         error: "",
         start: vi.fn(),
         concedeGame,
      });
   const content = () => (
      <HelmetProvider>
         <MemoryRouter>
            <PreferencesProvider>
               <TurnSoundProvider>
                  <GamePage online={online ? { ...online, game } : undefined} />
               </TurnSoundProvider>
            </PreferencesProvider>
         </MemoryRouter>
      </HelmetProvider>
   );
   setGame(game);
   const view = render(content());
   return {
      ...view,
      update(next: Game) {
         game = next;
         setGame(next);
         view.rerender(content());
      },
   };
}

it.each(["single", "online", "spectator"])("announces a lone call for %s without replaying it on updates or rejoining", mode => {
   vi.useFakeTimers();
   const game = fixture({ phase: "bidding2", turn: 1, seatNames: ["You", "West", "North", "East"] });
   const connection: Omit<OnlineGame, "game"> | undefined = mode === "single" ? undefined : {
      spectating: mode === "spectator", act: takeAction, saved: true, error: "", disabled: false, isHost: false,
      onRematch: vi.fn(), onLobby: vi.fn(), onLeave: vi.fn(),
   };
   const view = board(game, connection);
   const action = { type: "call", suit: "h", alone: true } as const;
   const called = applyAction(game, action);
   if (mode === "single") {
      act(() => workers.at(-1)!.onmessage?.({ data: { action } }));
      act(() => vi.advanceTimersByTime(1000));
   } else view.update(called);
   const ribbon = screen.getByRole("status", { name: "Going alone" });
   expect(ribbon).toHaveTextContent("West is going alone");
   expect(ribbon).toHaveTextContent("Hearts are trump · East sits out");
   expect(view.container.querySelector(".bid-toast")).not.toBeInTheDocument();
   act(() => vi.advanceTimersByTime(GOING_ALONE_NOTICE_MS - 1));
   expect(ribbon).toBeInTheDocument();
   act(() => vi.advanceTimersByTime(1));
   if (mode === "single") {
      expect(takeAction).toHaveBeenCalledExactlyOnceWith(action);
      view.update(called);
   }
   expect(screen.queryByRole("status", { name: "Going alone" })).not.toBeInTheDocument();
   expect(view.container.querySelector(".seat-1 .seat-alone-label")).toHaveTextContent("Going alone");
   expect(view.container.querySelector(".seat-3 .seat-detail")).toHaveTextContent("Sitting out");
   view.update({ ...called });
   expect(screen.queryByRole("status", { name: "Going alone" })).not.toBeInTheDocument();
   expect(sound.play).toHaveBeenCalledExactlyOnceWith("trump");
   view.unmount();
   const restored = board(called, connection);
   expect(screen.queryByRole("status", { name: "Going alone" })).not.toBeInTheDocument();
   expect(restored.container.querySelector(".seat-1 .seat-alone-label")).toHaveTextContent("Going alone");
});

it.each(["bidding1", "playing", "round_complete", "game_over"] as const)("renders concealed spectator hands without player controls during %s", phase => {
   const game = fixture({ phase, spectating: true, hands: Array.from({ length: 4 }, () => [null, null]) as unknown as Game["hands"],
      seatNames: ["Alice", "Bob", "Carol", "Dan"], teamNames: ["Team 1", "Team 2"], trump: phase === "bidding1" ? null : "s", maker: 0 });
   const send = vi.fn();
   board(game, { spectating: true, act: send, saved: true, error: "", disabled: false, isHost: false,
      onRematch: send, onLobby: send, onLeave: send });
   expect(screen.queryByRole("region", { name: "Your hand" })).not.toBeInTheDocument();
   expect(screen.queryByRole("button", { name: "Next Hand" })).not.toBeInTheDocument();
   expect(screen.queryByRole("button", { name: "Pass", exact: true })).not.toBeInTheDocument();
   expect(send).not.toHaveBeenCalled();
});

describe("Unlimited single-player thinking time", () => {
   it.each([
      "bidding1", "bidding2", "discard", "playing", "round_complete",
   ] as const)("waits for your input during %s, even after a month", (phase) => {
      vi.useFakeTimers();
      let game = newGame("easy", "You", () => phase === "discard" ? 0 : 0.84);
      if (phase === "bidding2") {
         for (let i = 0; i < 4; i++)
            game = applyAction(game, { type: "pass" });
      } else if (phase !== "bidding1") {
         game = applyAction(game, {
            type: "call", suit: suitOf(game.upCard), alone: false,
         });
         while (game.phase !== phase)
            game = applyAction(game, legalActions(game)[0]);
      }
      const action = legalActions(game)[0];
      const name = action.type === "play" || action.type === "discard"
         ? cardName(action.card)
         : action.type === "advance" ? "Next Hand" : "Pass";
      board(game);
      act(() => vi.advanceTimersByTime(OPENING_DEAL_MS));
      const control = screen.getByRole("button", { name });
      expect(control).toBeEnabled();

      act(() => vi.advanceTimersByTime(30 * 24 * 60 * 60 * 1000));

      expect(takeAction).not.toHaveBeenCalled();
      expect(concedeGame).not.toHaveBeenCalled();
      expect(workers).toHaveLength(0);
      expect(control).toBeEnabled();
      fireEvent.click(control);
      act(() => vi.advanceTimersByTime(400));
      expect(takeAction).toHaveBeenCalledExactlyOnceWith(action);
   });
});

describe.each(["single", "host", "guest"])(
   "No-calls summary for %s",
   (mode) => {
      it.each([0, 1] as const)(
         "shows unchanged totals after pass-out %i",
         (consecutivePassOuts) => {
            const send = vi.fn();
            let game = fixture({
               passes: 0,
               consecutivePassOuts,
               scores: [3, 5],
               teamNames: ["Our team", "Their team"],
               results: [
                  {
                     hand: 1,
                     maker: 2,
                     trump: "h",
                     alone: false,
                     tricks: [3, 2],
                     points: [1, 0],
                     scores: [3, 5],
                  },
               ],
            });
            for (let i = 0; i < 8; i++)
               game = applyAction(game, { type: "pass" });
            board(
               game,
               mode === "single"
                  ? undefined
                  : {
                       act: send,
                       saved: true,
                       error: "",
                       isHost: mode === "host",
                       disabled: false,
                       onRematch: vi.fn(),
                       onLobby: vi.fn(),
                       onLeave: vi.fn(),
                    }
            );
            const dialog = within(screen.getByRole("dialog"));
            expect(
               dialog.getByRole("heading", {
                  name: consecutivePassOuts
                     ? "No calls — Pass"
                     : "No calls — Re-deal",
               })
            ).toBeVisible();
            const table = within(
               dialog.getByRole("table", { name: "Current scores" })
            );
            expect(
               table
                  .getAllByRole("columnheader")
                  .map((cell) => cell.textContent)
            ).toEqual(["Team", "Total"]);
            expect(
               table.getAllByRole("cell").map((cell) => cell.textContent)
            ).toEqual(["5", "3"]);
            expect(
               table.getByRole("rowheader", { name: "Our team" })
            ).toBeVisible();
            expect(
               table.getByRole("rowheader", { name: "Their team" })
            ).toBeVisible();
            expect(dialog.queryByText(/called/)).not.toBeInTheDocument();
            expect(takeAction).not.toHaveBeenCalled();
            expect(send).not.toHaveBeenCalled();
            fireEvent.click(
               dialog.getByRole("button", { name: "Next Hand" })
            );
            expect(
               mode === "single" ? takeAction : send
            ).toHaveBeenCalledExactlyOnceWith({ type: "advance" });
         }
      );
   }
);

describe("Multiplayer game end", () => {
   it("lets guests ready up and shows the waiting message inside the button", () => {
      const connection = {
         act: takeAction, saved: true, error: "", isHost: false, disabled: false,
         onRematch: vi.fn(), onLobby: vi.fn(), onLeave: vi.fn(),
      };
      const game = fixture({
         phase: "round_complete", humanSeats: [true, false, true, false],
         nextHandReady: [false, true, true, true],
      });
      const view = board(game, connection);
      const dialog = within(screen.getByRole("dialog"));
      expect(dialog.queryByRole("list")).not.toBeInTheDocument();
      expect(dialog.queryByText(/Next hand ·/)).not.toBeInTheDocument();
      expect(dialog.queryByText("Waiting for players")).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "Next Hand" }));
      expect(takeAction).toHaveBeenCalledExactlyOnceWith({ type: "advance" });
      view.update({ ...game, nextHandReady: [true, true, true, true] });
      const waiting = screen.getByRole("button", { name: "Waiting for players" });
      expect(waiting).toBeDisabled();
      fireEvent.click(waiting);
      expect(takeAction).toHaveBeenCalledTimes(1);
      expect(dialog.getByRole("status")).toHaveTextContent("Waiting for players...");
      expect(waiting).toContainElement(dialog.getByRole("status"));
      expect(dialog.queryByRole("list")).not.toBeInTheDocument();
      expect(dialog.queryByText(/Next hand ·/)).not.toBeInTheDocument();
   });
   it("offers separate rematch and lobby actions to the host", () => {
      const onRematch = vi.fn(),
         onLobby = vi.fn(),
         onLeave = vi.fn();
      board(
         fixture({
            phase: "game_over",
            scores: [10, 4],
            teamNames: ["Shmut", "Team 2"],
         }),
         {
            act: vi.fn(),
            saved: true,
            error: "",
            isHost: true,
            disabled: false,
            onRematch,
            onLobby,
            onLeave,
         }
      );
      const dialog = within(screen.getByRole("dialog"));
      expect(
         dialog.getByRole("heading", { name: "Game Complete" })
      ).toBeInTheDocument();
      expect(dialog.getByRole("heading", { name: "Shmut wins!" })).toBeVisible();
      const scores = within(dialog.getByRole("group", { name: "Final scores" }));
      expect(scores.getByText("10")).toBeVisible();
      expect(scores.getByText("4")).toBeVisible();
      fireEvent.click(
         dialog.getByRole("button", { name: "Play Again", exact: true })
      );
      expect(onRematch).toHaveBeenCalledOnce();
      expect(onLobby).not.toHaveBeenCalled();
      fireEvent.click(dialog.getByRole("button", { name: "Back to Lobby" }));
      expect(onLobby).toHaveBeenCalledOnce();
      fireEvent.click(dialog.getByRole("button", { name: "Leave Lobby" }));
      expect(onLeave).toHaveBeenCalledOnce();
      expect(dialog.queryByRole("link", { name: "Home" })).not.toBeInTheDocument();
      expect(
         dialog.queryByRole("link", { name: "Leaderboard" })
      ).not.toBeInTheDocument();
   });

   it("shows disabled host actions with tooltips when you are a guest", async () => {
      const user = userEvent.setup();
      const onRematch = vi.fn(),
         onLobby = vi.fn(),
         onLeave = vi.fn();
      board(
         fixture({
            phase: "game_over",
            scores: [9, 11],
            teamNames: ["Shmut", "Team 2"],
         }),
         {
            act: vi.fn(),
            saved: true,
            error: "",
            isHost: false,
            disabled: false,
            onRematch,
            onLobby,
            onLeave,
         }
      );
      expect(
         screen.getByRole("heading", { name: "Team 2 wins!" })
      ).toBeInTheDocument();
      const playAgain = screen.getByRole("button", { name: "Play Again" });
      const backToLobby = screen.getByRole("button", { name: "Back to Lobby" });
      expect(playAgain).toBeVisible();
      expect(playAgain).toBeDisabled();
      expect(backToLobby).toBeVisible();
      expect(backToLobby).toBeDisabled();
      fireEvent.click(playAgain);
      fireEvent.click(backToLobby);
      expect(onRematch).not.toHaveBeenCalled();
      expect(onLobby).not.toHaveBeenCalled();
      const leaveLobby = screen.getByRole("button", { name: "Leave Lobby" });
      expect(leaveLobby).toBeEnabled();
      expect(screen.queryByRole("link", { name: "Home" })).not.toBeInTheDocument();
      fireEvent.click(leaveLobby);
      expect(onLeave).toHaveBeenCalledOnce();
      expect(
         screen.getByText(
            "Stay here. Your host can start another game or take everyone back to the lobby."
         )
      ).toBeVisible();
      await user.hover(playAgain.parentElement!);
      expect(await screen.findByRole("tooltip")).toHaveTextContent(
         "Only the host can start another game."
      );
      await user.unhover(playAgain.parentElement!);
      act(() => playAgain.parentElement!.focus());
      await user.tab();
      expect(backToLobby.parentElement).toHaveFocus();
      expect(await screen.findByRole("tooltip")).toHaveTextContent(
         "Only the host can return the group to the lobby."
      );
   });

   it.each([true, false])(
      "disables leaving while disconnected or busy (host=%s)",
      (isHost) => {
         const onLeave = vi.fn();
         board(fixture({ phase: "game_over", scores: [10, 4] }), {
            act: vi.fn(),
            saved: true,
            error: "",
            isHost,
            disabled: true,
            onRematch: vi.fn(),
            onLobby: vi.fn(),
            onLeave,
         });
         const button = screen.getByRole("button", { name: "Leave Lobby" });
         expect(button).toBeDisabled();
         fireEvent.click(button);
         expect(onLeave).not.toHaveBeenCalled();
      }
   );

   it("shows only Stop Watching without Leave Lobby or host-waiting copy for spectators on game_over", () => {
      const onLeave = vi.fn();
      board(
         fixture({
            phase: "game_over",
            spectating: true,
            scores: [10, 6],
            teamNames: ["Team 1", "Team 2"],
            hands: Array.from({ length: 4 }, () => []) as unknown as Game["hands"],
         }),
         {
            spectating: true,
            act: vi.fn(),
            saved: true,
            error: "",
            isHost: false,
            disabled: false,
            onRematch: vi.fn(),
            onLobby: vi.fn(),
            onLeave,
         }
      );
      const dialog = within(screen.getByRole("dialog"));
      expect(
         dialog.getByRole("heading", { name: "Game Complete" })
      ).toBeInTheDocument();
      expect(
         dialog.queryByRole("button", { name: "Leave Lobby" })
      ).not.toBeInTheDocument();
      expect(dialog.queryByText(/Waiting for host/i)).not.toBeInTheDocument();
      expect(
         dialog.queryByText(/Your host can start another game/i)
      ).not.toBeInTheDocument();
      const stopWatching = dialog.getByRole("button", {
         name: "Stop Watching",
      });
      expect(stopWatching).toBeEnabled();
      fireEvent.click(stopWatching);
      expect(onLeave).toHaveBeenCalledOnce();
   });
});

describe("Multiplayer opening animations", () => {
   const online = (): Omit<OnlineGame, "game"> => ({
      act: vi.fn(),
      saved: true,
      error: "",
      isHost: false,
      disabled: false,
      onRematch: vi.fn(),
      onLobby: vi.fn(),
      onLeave: vi.fn(),
   });

   it("ignores obsolete server inactivity warnings", () => {
      const connection = { ...online(), idleWarning: true };
      const game = fixture();
      const view = board(game, connection);
      expect(screen.queryByText(/removed for inactivity/)).not.toBeInTheDocument();
      connection.idleWarning = false;
      view.update({ ...game });
      expect(screen.queryByText(/removed for inactivity/)).not.toBeInTheDocument();
   });

   it("shows a remote order, flies the upcard into your hand, and animates your discard", () => {
      vi.useFakeTimers();
      const game = {
         ...newGame("easy", "You", () => 0.84),
         dealer: 0 as const,
         turn: 1 as const,
         passes: 1,
      };
      const connection = online();
      const view = board(game, connection);
      const ordered = applyAction(game, {
         type: "call",
         suit: suitOf(game.upCard),
         alone: false,
      });
      view.update(ordered);
      expect(screen.getByText("Ordered Up")).toBeInTheDocument();
      act(() => vi.advanceTimersByTime(1250));
      expect(document.querySelector(".opening-flight")).toBeInTheDocument();
      expect(
         document.querySelector(".hand-card-in-flight")
      ).toBeInTheDocument();
      expect(document.querySelectorAll(".hand-card")).toHaveLength(6);
      act(() => vi.advanceTimersByTime(550));
      expect(document.querySelector(".hand-card-received")).toBeInTheDocument();
      act(() => vi.advanceTimersByTime(100));
      const card = within(
         screen.getByRole("region", { name: "Your hand" })
      ).getAllByRole("button")[0];
      fireEvent.click(card);
      expect(connection.act).toHaveBeenCalledOnce();
      const action = vi.mocked(connection.act).mock.calls[0][0];
      view.update(applyAction(ordered, action));
      expect(document.querySelector(".hand-card-discarding .euchre-card")).toBe(
         card
      );
      expect(card).toBeDisabled();
      act(() => vi.advanceTimersByTime(400));
      expect(document.querySelectorAll(".hand-card")).toHaveLength(5);
      expect(
         screen.getByRole("group", { name: "Current trick" })
      ).toBeInTheDocument();
      expect(workers).toHaveLength(0);
      expect(takeAction).not.toHaveBeenCalled();
   });

   it("renders an unknown opponent discard as a card back after the pickup", () => {
      vi.useFakeTimers();
      const game = fixture();
      const connection = online();
      const view = board(game, connection);
      const ordered = applyAction(game, {
         type: "call",
         suit: "s",
         alone: false,
      });
      const discarded = applyAction(ordered, {
         type: "discard",
         card: ordered.hands[3][0],
      });
      const redact = (next: Game) => ({
         ...next,
         hands: next.hands.map((hand, seat) =>
            seat === 0 ? hand : Array(hand.length).fill(null)
         ),
      });
      view.update(redact(ordered));
      view.update(redact(discarded));
      expect(document.querySelector(".kitty-picking-up")).toBeInTheDocument();
      act(() => vi.advanceTimersByTime(550));
      expect(document.querySelector(".opening-flight img")).toHaveAttribute(
         "src",
         "/cards/back.svg"
      );
      expect(
         document.querySelector(".opening-flight .euchre-card")
      ).not.toBeInTheDocument();
      act(() => vi.advanceTimersByTime(400));
      expect(document.querySelector(".opening-flight")).not.toBeInTheDocument();
      expect(connection.act).not.toHaveBeenCalled();
   });
});

beforeEach(() => {
   accountUser = null;
   vi.mocked(useAuth).mockImplementation(
      () => ({ user: accountUser } as ReturnType<typeof useAuth>)
   );
   takeAction.mockReset();
   concedeGame.mockReset();
   sound.play.mockReset();
   turnSoundPlay.mockReset();
   workers.length = 0;
   vi.stubGlobal("Worker", TestWorker);
});

describe("Leaving from match details", () => {
   it("pauses solo play and only concedes after confirmation", () => {
      vi.useFakeTimers();
      board(fixture({ turn: 1 }));
      fireEvent.click(screen.getByRole("button", { name: "Match details" }));
      fireEvent.click(screen.getByRole("button", { name: "Concede" }));
      const dialog = within(
         screen.getByRole("dialog", { name: "Concede the game?" })
      );
      expect(
         dialog.getByText(
            "Are you sure you want to concede? Only finished games count toward your statistics."
         )
      ).toBeVisible();
      expect(screen.getByRole("main")).toHaveAttribute(
         "data-opening-paused", "true"
      );
      act(() => vi.advanceTimersByTime(3000));
      expect(takeAction).not.toHaveBeenCalled();
      expect(concedeGame).not.toHaveBeenCalled();
      fireEvent.click(dialog.getByRole("button", { name: "Keep Playing" }));
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
      expect(screen.getByRole("main")).toHaveAttribute(
         "data-opening-paused", "false"
      );
      expect(screen.getByRole("button", { name: "Match details" })).toHaveFocus();
      expect(concedeGame).not.toHaveBeenCalled();
      fireEvent.click(screen.getByRole("button", { name: "Match details" }));
      fireEvent.click(screen.getByRole("button", { name: "Concede" }));
      fireEvent.click(
         within(screen.getByRole("dialog")).getByRole("button", {
            name: "Concede",
         })
      );
      expect(concedeGame).toHaveBeenCalledOnce();
   });

   it.each([true, false])(
      "uses the multiplayer leave flow (host=%s)",
      (isHost) => {
         const onLeave = vi.fn();
         board(fixture(), {
            act: vi.fn(),
            saved: true,
            error: "",
            isHost,
            disabled: false,
            onRematch: vi.fn(),
            onLobby: vi.fn(),
            onLeave,
         });
         fireEvent.click(screen.getByRole("button", { name: "Match details" }));
         fireEvent.click(screen.getByRole("button", { name: "Leave Game" }));
         expect(onLeave).toHaveBeenCalledOnce();
         expect(concedeGame).not.toHaveBeenCalled();
      }
   );

   it("disables leaving while multiplayer is busy or disconnected", () => {
      const onLeave = vi.fn();
      board(fixture(), {
         act: vi.fn(),
         saved: true,
         error: "",
         isHost: false,
         disabled: true,
         onRematch: vi.fn(),
         onLobby: vi.fn(),
         onLeave,
      });
      fireEvent.click(screen.getByRole("button", { name: "Match details" }));
      const button = screen.getByRole("button", { name: "Leave Game" });
      expect(button).toBeDisabled();
      fireEvent.click(button);
      expect(onLeave).not.toHaveBeenCalled();
   });
});

function completeTrick(alone = false, count = 1): Game {
   let game = newGame("easy", "You", () => 0.84);
   while (
      game.phase !== "trick_complete" ||
      game.completedTricks.length !== count
   ) {
      const actions = legalActions(game);
      game = applyAction(
         game,
         actions.find(
            (action) => action.type === "call" && action.alone === alone
         ) ?? actions[0]
      );
   }
   return game;
}

describe("Trick collection", () => {
   it.each([false, true])(
      "holds every card, then sweeps before advancing (alone=%s)",
      (alone) => {
         vi.useFakeTimers();
         const game = completeTrick(alone);
         const view = board(game);
         const trick = screen.getByRole("group", { name: "Current trick" });
         expect(trick.querySelectorAll(".trick-card")).toHaveLength(
            alone ? 3 : 4
         );
         expect(sound.play).toHaveBeenCalledWith("play");
         act(() => vi.advanceTimersByTime(999));
         expect(trick).not.toHaveClass("is-collecting");
         expect(takeAction).not.toHaveBeenCalled();
         expect(sound.play).not.toHaveBeenCalledWith("trick");
         act(() => vi.advanceTimersByTime(1));
         expect(trick).toHaveClass("is-collecting");
         expect(sound.play).toHaveBeenLastCalledWith("trick");
         act(() => vi.advanceTimersByTime(449));
         expect(takeAction).not.toHaveBeenCalled();
         act(() => vi.advanceTimersByTime(1));
         expect(takeAction).toHaveBeenCalledExactlyOnceWith({
            type: "advance",
         });
         view.update(applyAction(game, { type: "advance" }));
         expect(trick.querySelectorAll(".trick-card")).toHaveLength(0);
         expect(trick.querySelectorAll(".card-placeholder")).toHaveLength(
            alone ? 3 : 4
         );
         expect(trick).not.toHaveClass("is-collecting");
      }
   );

   it("pauses the hold and collection while match details are open", () => {
      vi.useFakeTimers();
      board(completeTrick());
      act(() => vi.advanceTimersByTime(600));
      fireEvent.click(screen.getByRole("button", { name: "Match details" }));
      act(() => vi.advanceTimersByTime(5000));
      expect(sound.play).not.toHaveBeenCalledWith("trick");
      fireEvent.keyDown(document, { key: "Escape" });
      act(() => vi.advanceTimersByTime(399));
      expect(sound.play).not.toHaveBeenCalledWith("trick");
      act(() => vi.advanceTimersByTime(1));
      expect(sound.play).toHaveBeenCalledWith("trick");
      act(() => vi.advanceTimersByTime(200));
      fireEvent.click(screen.getByRole("button", { name: "Match details" }));
      act(() => vi.advanceTimersByTime(5000));
      expect(takeAction).not.toHaveBeenCalled();
      fireEvent.keyDown(document, { key: "Escape" });
      act(() => vi.advanceTimersByTime(249));
      expect(takeAction).not.toHaveBeenCalled();
      act(() => vi.advanceTimersByTime(1));
      expect(takeAction).toHaveBeenCalledExactlyOnceWith({ type: "advance" });
      expect(
         sound.play.mock.calls.filter(([name]) => name === "trick")
      ).toHaveLength(1);
   });

   it("collects consecutive tricks and clears the final trick before the summary", () => {
      vi.useFakeTimers();
      const first = completeTrick();
      const view = board(first);
      const trick = screen.getByRole("group", { name: "Current trick" });
      act(() => vi.advanceTimersByTime(1000));
      act(() => vi.advanceTimersByTime(450));
      view.update(applyAction(first, { type: "advance" }));
      const final = completeTrick(false, 5);
      view.update(final);
      expect(trick.querySelectorAll(".trick-card")).toHaveLength(4);
      expect(trick).not.toHaveClass("is-collecting");
      act(() => vi.advanceTimersByTime(1000));
      expect(trick).toHaveClass("is-collecting");
      act(() => vi.advanceTimersByTime(450));
      expect(takeAction).toHaveBeenCalledTimes(2);
      view.update(applyAction(final, { type: "advance" }));
      expect(trick.querySelectorAll(".trick-card")).toHaveLength(0);
      expect(sound.play).toHaveBeenLastCalledWith("round");
   });

   it("cancels a pending collection when leaving the board", () => {
      vi.useFakeTimers();
      const view = board(completeTrick());
      act(() => vi.advanceTimersByTime(1000));
      view.unmount();
      act(() => vi.advanceTimersByTime(5000));
      expect(takeAction).not.toHaveBeenCalled();
   });
});
afterEach(() => {
   vi.useRealTimers();
   vi.unstubAllGlobals();
});

describe.each(["single", "multiplayer"])(
   "Advance card selection in %s",
   (mode) => {
      function waitingGame(): Game {
         return fixture({
            phase: "playing",
            turn: 3,
            trump: "s",
            maker: 1,
            hands: [
               ["9c", "Ac", "Jc", "Ah", "Kd"],
               ["10c", "Qc", "Kc", "10d", "Jd"],
               ["9d", "Qd", "Ad", "10s", "Ks"],
               ["9s", "Qs", "9h", "10h", "Qh"],
            ],
            kitty: ["Js", "Kh", "Jh", "As"],
         });
      }

      function setup(game = waitingGame()) {
         const connection: Omit<OnlineGame, "game"> = {
            act: takeAction,
            saved: true,
            error: "",
            isHost: false,
            disabled: false,
            onRematch: vi.fn(),
            onLobby: vi.fn(),
            onLeave: vi.fn(),
         };
         const view = board(
            game,
            mode === "multiplayer" ? connection : undefined
         );
         const hand = within(screen.getByRole("region", { name: "Your hand" }));
         return { ...view, hand, connection };
      }

      it("lets you replace or cancel the selected card without playing early", () => {
         const game = waitingGame();
         const view = setup(game);
         const club = view.hand.getByRole("button", { name: "9 of clubs" });
         const bower = view.hand.getByRole("button", { name: "Jack of clubs" });
         expect(
            view.hand
               .getAllByRole("button")
               .every((card) => !card.hasAttribute("disabled"))
         ).toBe(true);
         fireEvent.click(club);
         expect(club).toHaveAttribute("aria-pressed", "true");
         expect(club).toHaveClass(cardStyles.cardSelected);
         fireEvent.click(bower);
         expect(club).not.toHaveAttribute("aria-pressed", "true");
         expect(bower).toHaveAttribute("aria-pressed", "true");
         fireEvent.click(bower);
         expect(bower).not.toHaveAttribute("aria-pressed", "true");
         expect(takeAction).not.toHaveBeenCalled();
         view.update(applyAction(game, { type: "play", card: "9s" }));
         expect(takeAction).not.toHaveBeenCalled();
         expect(bower).toBeEnabled();
      });

      it("plays a legal selection exactly once when your turn arrives, including the left bower", () => {
         const game = waitingGame();
         const view = setup(game);
         fireEvent.click(
            view.hand.getByRole("button", { name: "Jack of clubs" })
         );
         expect(takeAction).not.toHaveBeenCalled();
         const next = applyAction(game, { type: "play", card: "9s" });
         view.update(next);
         expect(takeAction).toHaveBeenCalledExactlyOnceWith({
            type: "play",
            card: "Jc",
         });
         expect(
            view.hand.queryByRole("button", { pressed: true })
         ).not.toBeInTheDocument();
         view.update({ ...next });
         expect(takeAction).toHaveBeenCalledTimes(1);
      });

      it("clears an illegal selection and leaves legal cards available for normal play", () => {
         const game = waitingGame();
         const view = setup(game);
         fireEvent.click(view.hand.getByRole("button", { name: "9 of clubs" }));
         view.update(applyAction(game, { type: "play", card: "9s" }));
         expect(takeAction).not.toHaveBeenCalled();
         expect(
            view.hand.queryByRole("button", { pressed: true })
         ).not.toBeInTheDocument();
         expect(
            view.hand.getByRole("button", { name: "9 of clubs" })
         ).toBeDisabled();
         const bower = view.hand.getByRole("button", { name: "Jack of clubs" });
         expect(bower).toBeEnabled();
         fireEvent.click(bower);
         expect(takeAction).toHaveBeenCalledExactlyOnceWith({
            type: "play",
            card: "Jc",
         });
      });

      it("keeps the selection through other players' turns before checking legality", () => {
         let game: Game = { ...waitingGame(), turn: 1 };
         const view = setup(game);
         const club = view.hand.getByRole("button", { name: "9 of clubs" });
         fireEvent.click(club);
         for (const card of ["10c", "9d"] as const) {
            game = applyAction(game, { type: "play", card });
            view.update(game);
            expect(club).toHaveAttribute("aria-pressed", "true");
            expect(takeAction).not.toHaveBeenCalled();
         }
         view.update(applyAction(game, { type: "play", card: "9s" }));
         expect(takeAction).toHaveBeenCalledExactlyOnceWith({
            type: "play",
            card: "9c",
         });
      });

      it("allows selecting the next lead while a completed trick is being collected", () => {
         let game = waitingGame();
         for (const card of ["9s", "Jc", "10c", "Ks"] as const)
            game = applyAction(game, { type: "play", card });
         expect(game.phase).toBe("trick_complete");
         expect(game.turn).toBe(0);
         const view = setup(game);
         const club = view.hand.getByRole("button", { name: "9 of clubs" });
         fireEvent.click(club);
         expect(club).toHaveAttribute("aria-pressed", "true");
         expect(takeAction).not.toHaveBeenCalled();
         view.update(applyAction(game, { type: "advance" }));
         expect(takeAction).toHaveBeenCalledExactlyOnceWith({
            type: "play",
            card: "9c",
         });
      });

      it("waits until match details close before playing a selected card", () => {
         const game = waitingGame();
         const view = setup(game);
         fireEvent.click(
            view.hand.getByRole("button", { name: "Jack of clubs" })
         );
         fireEvent.click(screen.getByRole("button", { name: "Match details" }));
         view.update(applyAction(game, { type: "play", card: "9s" }));
         expect(takeAction).not.toHaveBeenCalled();
         expect(
            view.hand.getByRole("button", { name: "Jack of clubs" })
         ).toHaveAttribute("aria-pressed", "true");
         fireEvent.keyDown(document, { key: "Escape" });
         expect(takeAction).toHaveBeenCalledExactlyOnceWith({
            type: "play",
            card: "Jc",
         });
      });

      it.each([
         "new game",
         "new hand",
         "round end",
         "sitting out",
         "missing card",
      ])(
         "clears the selection on %s without submitting a stale card",
         (change) => {
            const game = waitingGame();
            const view = setup(game);
            fireEvent.click(
               view.hand.getByRole("button", { name: "Jack of clubs" })
            );
            const changes: Partial<Game> =
               change === "new game"
                  ? { id: "another-game" }
                  : change === "new hand"
                  ? { handNumber: game.handNumber + 1 }
                  : change === "round end"
                  ? { phase: "round_complete" }
                  : change === "sitting out"
                  ? { sittingOut: 0 }
                  : {
                       hands: game.hands.map((hand, seat) =>
                          seat === 0
                             ? hand.filter((card) => card !== "Jc")
                             : hand
                       ),
                    };
            view.update({ ...game, turn: 0, ...changes });
            expect(takeAction).not.toHaveBeenCalled();
            expect(
               view.hand.queryByRole("button", { pressed: true })
            ).not.toBeInTheDocument();
            view.update({ ...game, turn: 0 });
            expect(takeAction).not.toHaveBeenCalled();
         }
      );

      it("keeps cards inactive during bidding and while your partner goes alone", () => {
         const game = waitingGame();
         const view = setup({ ...game, phase: "bidding2" });
         expect(view.hand.queryAllByRole("button")).toHaveLength(0);
         view.update({ ...game, alone: true, maker: 2, sittingOut: 0 });
         expect(view.hand.queryAllByRole("button")).toHaveLength(0);
      });

      if (mode === "multiplayer")
         it("holds a selection while disconnected or submitting another action", () => {
            const game = waitingGame();
            const view = setup(game);
            fireEvent.click(
               view.hand.getByRole("button", { name: "Jack of clubs" })
            );
            view.connection.disabled = true;
            const next = applyAction(game, { type: "play", card: "9s" });
            view.update(next);
            expect(takeAction).not.toHaveBeenCalled();
            expect(
               view.hand.getByRole("button", { name: "Jack of clubs" })
            ).toBeDisabled();
            view.connection.disabled = false;
            view.update(next);
            expect(takeAction).toHaveBeenCalledExactlyOnceWith({
               type: "play",
               card: "Jc",
            });
         });
   }
);

describe("Quiet Table game controls", () => {
   it("uses the current profile icon in solo games, including after a profile change", () => {
      accountUser = { id: "alice", name: "Alice", profile_icon: "sparkles" };
      const game = fixture({ playerName: "Alice" });
      const view = board(game);
      const playerIcon = () => view.container.querySelector(".seat-0 .seat-icon");
      expect(playerIcon()).toHaveAttribute("data-icon", "sparkles");
      for (const seat of [1, 2, 3])
         expect(view.container.querySelector(`.seat-${seat} .seat-icon`))
            .toHaveAttribute("data-icon", "robot");

      accountUser = { ...accountUser, profile_icon: "cat" };
      view.update(game);
      expect(playerIcon()).toHaveAttribute("data-icon", "cat");
   });

   it("uses the default person icon for a solo guest", () => {
      const view = board(fixture());
      expect(view.container.querySelector(".seat-0 .seat-icon"))
         .toHaveAttribute("data-icon", "user");
   });

   it.each([false, true])(
      "uses the table's player icons in multiplayer (spectating=%s)",
      (spectating) => {
         accountUser = { id: "alice", name: "Alice", profile_icon: "sparkles" };
         const view = board(fixture({
            humanSeats: [true, false, true, false],
            seatIcons: ["cat", "cat", "dog", "dog"],
         }), {
            spectating,
            act: vi.fn(),
            saved: true,
            error: "",
            disabled: false,
            isHost: false,
            onRematch: vi.fn(),
            onLobby: vi.fn(),
            onLeave: vi.fn(),
         });
         for (const [seat, icon] of ["cat", "robot", "dog", "robot"].entries())
            expect(view.container.querySelector(`.seat-${seat} .seat-icon`))
               .toHaveAttribute("data-icon", icon);
      }
   );

   it("shows single-player bot initials in compact seat badges", () => {
      const game = fixture({ seatNames: ["You", "Mary", "Duffy", "Tim"] });
      board(game);
      expect(
         Array.from(document.querySelectorAll(".seat-badge"), (badge) => badge.textContent).sort()
      ).toEqual(["D", "M", "T", "Y"]);
      for (const name of ["Mary", "Duffy", "Tim"])
         expect(screen.getByText(name, { selector: ".seat-full-name" })).toBeInTheDocument();
   });

   it("keeps multiplayer bot numbers when the table is rotated", () => {
      board(fixture({
         playerName: "Alice",
         seatNames: ["Alice", "Bot 2", "Bob", "Bot 1"],
         humanSeats: [true, false, true, false],
      }));
      expect(document.querySelector(".seat-1 .seat-badge")).toHaveTextContent("B2");
      expect(document.querySelector(".seat-2 .seat-badge")).toHaveTextContent("B");
      expect(document.querySelector(".seat-3 .seat-badge")).toHaveTextContent("B1");
   });

   it("keeps the regular bot play delay at 500ms", () => {
      vi.useFakeTimers();
      board(fixture({ phase: "playing", turn: 1, trump: "s", maker: 0 }));
      act(() =>
         workers[0].onmessage?.({
            data: { action: { type: "play", card: "9c" } },
         })
      );
      act(() => vi.advanceTimersByTime(499));
      expect(takeAction).not.toHaveBeenCalled();
      act(() => vi.advanceTimersByTime(1));
      expect(takeAction).toHaveBeenCalledExactlyOnceWith({
         type: "play",
         card: "9c",
      });
   });

   it("shows only a card back when a bot discards after the longer opening pause", () => {
      vi.useFakeTimers();
      board(
         fixture({ phase: "discard", turn: 3, dealer: 3, maker: 0, trump: "s" })
      );
      act(() =>
         workers[0].onmessage?.({
            data: { action: { type: "discard", card: "As" } },
         })
      );
      act(() => vi.advanceTimersByTime(999));
      expect(document.querySelector(".opening-flight")).not.toBeInTheDocument();
      act(() => vi.advanceTimersByTime(1));
      expect(document.querySelector(".opening-flight img")).toHaveAttribute(
         "src",
         "/cards/back.svg"
      );
      expect(
         document.querySelector(".opening-flight .euchre-card")
      ).not.toBeInTheDocument();
      expect(takeAction).not.toHaveBeenCalled();
      act(() => vi.advanceTimersByTime(400));
      expect(takeAction).toHaveBeenCalledExactlyOnceWith({
         type: "discard",
         card: "As",
      });
   });

   it("waits for the full deal and reveal before starting a bot", () => {
      vi.useFakeTimers();
      board(fixture({ turn: 1, passes: 0 }));
      expect(document.querySelector(".hand-dealing")).toBeInTheDocument();
      expect(workers).toHaveLength(0);
      act(() => vi.advanceTimersByTime(OPENING_DEAL_MS - 1));
      expect(workers).toHaveLength(0);
      act(() => vi.advanceTimersByTime(1));
      expect(workers).toHaveLength(1);
   });

   it.each(["single player", "multiplayer"])("deals four mini hands and reveals yours on every new hand in %s", (mode) => {
      vi.useFakeTimers();
      const game = fixture({ turn: 0, passes: 0 });
      const view = board(game, mode === "multiplayer" ? {
         act: takeAction, saved: true, error: "", isHost: false, disabled: false,
         onRematch: vi.fn(), onLobby: vi.fn(), onLeave: vi.fn(),
      } : undefined);
      expect(document.querySelectorAll(".deal-mini-hand")).toHaveLength(4);
      expect(document.querySelectorAll(".deal-hidden-card")).toHaveLength(20);
      expect(document.querySelectorAll(".deal-flight")).toHaveLength(24);
      expect(screen.queryByRole("region", { name: "Your hand" })).not.toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Pass" })).not.toBeInTheDocument();
      expect(document.querySelector(".kitty-dealing")).toHaveAttribute("aria-hidden", "true");
      act(() => vi.advanceTimersByTime(OPENING_DEAL_MS));
      expect(document.querySelector(".seat-0 .hidden-hand")).not.toBeInTheDocument();
      expect(document.querySelector(".deal-overlay")).not.toBeInTheDocument();
      expect(screen.getByRole("region", { name: "Your hand" })).toBeVisible();
      expect(screen.getByRole("button", { name: "Pass" })).toBeEnabled();

      const summary = { ...game, phase: "round_complete" as const };
      view.update(summary);
      view.update(applyAction(summary, { type: "advance" }));
      expect(document.querySelectorAll(".deal-overlay")).toHaveLength(1);
      expect(document.querySelectorAll(".deal-mini-hand")).toHaveLength(4);
      expect(document.querySelector(".kitty-dealing")).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Pass" })).not.toBeInTheDocument();
      act(() => vi.advanceTimersByTime(OPENING_DEAL_MS - 1));
      expect(screen.queryByRole("region", { name: "Your hand" })).not.toBeInTheDocument();
      expect(takeAction).not.toHaveBeenCalled();
      act(() => vi.advanceTimersByTime(1));
      expect(document.querySelector(".deal-overlay")).not.toBeInTheDocument();
      expect(screen.getByRole("region", { name: "Your hand" })).toBeVisible();
      expect(screen.getByRole("button", { name: "Pass" })).toBeEnabled();
   });

   it("folds and turns down the kitty before enabling second-round bidding", () => {
      vi.useFakeTimers();
      let game = fixture({ dealer: 0, passes: 3 });
      const view = board(game);
      takeAction.mockImplementation((action) => {
         game = applyAction(game, action);
         view.update(game);
      });
      fireEvent.click(screen.getByRole("button", { name: "Pass" }));
      expect(document.querySelector(".kitty-turning")).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Pass" })).toBeDisabled();
      act(() => vi.advanceTimersByTime(800));
      expect(document.querySelector(".kitty-facedown")).toBeInTheDocument();
      expect(
         screen.getByRole("img", { name: "Turned-down upcard" })
      ).toBeInTheDocument();
      expect(
         screen.queryByRole("img", {
            name: "Face-down cards beneath the upcard",
         })
      ).not.toBeInTheDocument();
      expect(
         screen.queryByRole("button", { name: /Spades/i })
      ).not.toBeInTheDocument();
      expect(
         screen.getByRole("group", { name: `${seatName(game, game.turn)} · Current turn` })
      ).toBeInTheDocument();
      expect(workers).toHaveLength(1);
   });

   it("receives the upcard into your hand and animates the chosen discard out", () => {
      vi.useFakeTimers();
      let game: Game = {
         ...newGame("easy", "You", () => 0.84),
         dealer: 0,
         turn: 0,
         passes: 3,
      };
      const view = board(game);
      takeAction.mockImplementation((action) => {
         game = applyAction(game, action);
         view.update(game);
      });
      fireEvent.click(screen.getByRole("button", { name: /Pick up/i }));
      expect(document.querySelectorAll(".hand-card")).toHaveLength(6);
      expect(
         document.querySelector(".hand-card-in-flight")
      ).toBeInTheDocument();
      expect(document.querySelector(".opening-flight")).toBeInTheDocument();
      act(() => vi.advanceTimersByTime(550));
      const hand = within(screen.getByRole("region", { name: "Your hand" }));
      expect(document.querySelector(".hand-card-received")).toBeInTheDocument();
      expect(
         hand
            .getAllByRole("button")
            .every((button) => button.hasAttribute("disabled"))
      ).toBe(true);
      for (const card of hand.getAllByRole("button")) {
         expect(card).not.toHaveClass(cardStyles.cardDisabled);
      }
      fireEvent.click(hand.getAllByRole("button")[0]);
      expect(takeAction).toHaveBeenCalledTimes(1);
      act(() => vi.advanceTimersByTime(100));
      expect(
         document.querySelector(".hand-card-received")
      ).not.toBeInTheDocument();
      const cards = hand.getAllByRole("button");
      expect(cards.every((button) => !button.hasAttribute("disabled"))).toBe(
         true
      );
      fireEvent.click(cards[0]);
      expect(document.querySelector(".hand-card-discarding .euchre-card")).toBe(
         cards[0]
      );
      expect(cards[0]).toBeDisabled();
      expect(
         document.querySelector(
            '.hand-card-discarding img[src$="/cards/back.svg"]'
         )
      ).not.toBeInTheDocument();
      expect(
         document.querySelector(".hand-card-discarding")
      ).toBeInTheDocument();
      expect(document.querySelector(".opening-flight")).not.toBeInTheDocument();
      act(() => vi.advanceTimersByTime(400));
      expect(game.phase).toBe("playing");
      expect(game.hands[0]).toHaveLength(5);
      expect(takeAction).toHaveBeenCalledTimes(2);
   });

   it("preserves trick slots and hides the empty hand placeholder after the last card", () => {
      let game = newGame("easy", "You", () => 0.84);
      while (game.hands[0].length > 0) {
         const actions = legalActions(game);
         game = applyAction(
            game,
            actions.find((action) => action.type === "call" && !action.alone) ??
               actions[0]
         );
      }
      board(game);
      const trick = within(
         screen.getByRole("group", { name: "Current trick" })
      );
      expect(trick.getAllByRole("group")).toHaveLength(4);
      expect(
         trick.getByRole("group", { name: "You played" })
      ).toBeInTheDocument();
      const hand = screen.getByRole("region", { name: "Your hand" });
      expect(within(hand).queryAllByRole("button")).toHaveLength(0);
      expect(hand.querySelector(".hand-placeholder")).not.toBeInTheDocument();
   });

   it("omits the sitting-out partner's trick slot during a lone hand", () => {
      let game = newGame("easy", "You", () => 0.84);
      const call = legalActions(game).find(
         (action) => action.type === "call" && action.alone
      )!;
      game = applyAction(game, call);
      while (game.phase !== "playing")
         game = applyAction(game, legalActions(game)[0]);
      board(game);
      const trick = within(
         screen.getByRole("group", { name: "Current trick" })
      );
      expect(trick.getAllByRole("group")).toHaveLength(3);
      expect(
         trick.queryByRole("group", { name: "Partner card slot" })
      ).not.toBeInTheDocument();
   });

   it("shows scores in circles while trump is being decided", () => {
      board(fixture({ scores: [3, 5] }));
      const ours = within(
         screen.getByRole("group", { name: "Your team scoreboard" })
      );
      const theirs = within(
         screen.getByRole("group", { name: "Opponents scoreboard" })
      );
      expect(
         ours.getByRole("img", { name: "Your team: Choosing trump, 3 points" })
      ).toBeInTheDocument();
      expect(
         theirs.getByRole("img", {
            name: "Opponents: Choosing trump, 5 points",
         })
      ).toBeInTheDocument();
      expect(
         ours.getByRole("img", { name: "0 of 5 tricks won" })
      ).toBeInTheDocument();
      expect(
         theirs.getByRole("img", { name: "0 of 5 tricks won" })
      ).toBeInTheDocument();
      expect(
         screen.getByRole("button", { name: "Match details" })
      ).toHaveTextContent("");
   });

   it.each([2, 3] as const)(
      "assigns partnership roles when seat %i calls trump",
      (maker) => {
         board(
            fixture({
               phase: "playing",
               trump: "h",
               maker,
               scores: [3, 5],
               tricks: [1, 2],
            })
         );
         const ours = within(
            screen.getByRole("group", { name: "Your team scoreboard" })
         );
         const theirs = within(
            screen.getByRole("group", { name: "Opponents scoreboard" })
         );
         expect(
            ours.getByRole("img", {
               name: `Your team: ${
                  maker === 2 ? "Makers" : "Defenders"
               }, 3 points`,
            })
         ).toBeInTheDocument();
         expect(
            theirs.getByRole("img", {
               name: `Opponents: ${
                  maker === 2 ? "Defenders" : "Makers"
               }, 5 points`,
            })
         ).toBeInTheDocument();
         expect(
            ours.getByRole("img", { name: "1 of 5 tricks won" })
         ).toBeInTheDocument();
         expect(
            theirs.getByRole("img", { name: "2 of 5 tricks won" })
         ).toBeInTheDocument();
         expect(
            screen.getByRole("img", { name: "hearts trump" })
         ).toBeInTheDocument();
      }
   );

   it("resets trick markers and roles while preserving scores for the next hand", () => {
      let game = newGame("easy", "You", () => 0.84);
      while (game.phase !== "round_complete") {
         const actions = legalActions(game);
         game = applyAction(
            game,
            actions.find((action) => action.type === "call" && !action.alone) ??
               actions[0]
         );
      }
      const scores = game.scores;
      game = applyAction(game, { type: "advance" }, () => 0.5);
      board(game);
      for (const [side, name] of ["Your team", "Opponents"].entries()) {
         const score = within(
            screen.getByRole("group", { name: `${name} scoreboard` })
         );
         expect(
            score.getByRole("img", {
               name: `${name}: Choosing trump, ${scores[side]} points`,
            })
         ).toBeInTheDocument();
         expect(
            score.getByRole("img", { name: "0 of 5 tricks won" })
         ).toBeInTheDocument();
      }
   });

   it("highlights the current player and keeps your player card above the hint", () => {
      board(fixture());
      const you = screen.getByRole("group", { name: "You · Current turn" });
      expect(you).toHaveAttribute("aria-current", "true");
      expect(
         document.querySelectorAll('.player-seat-card[aria-current="true"]')
      ).toHaveLength(1);
      expect(
         you.compareDocumentPosition(
            screen.getByRole("group", { name: "Game status and actions" })
         ) & Node.DOCUMENT_POSITION_FOLLOWING
      ).toBeTruthy();
      expect(
         screen.getByRole("img", { name: "Face-down cards beneath the upcard" })
      ).toBeInTheDocument();
   });
   it("keeps the bidding hand readable and sends the selected alone bid", () => {
      vi.useFakeTimers();
      board(fixture());
      const hand = screen.getByRole("region", { name: "Your hand" });
      expect(within(hand).queryAllByRole("button")).toHaveLength(0);
      expect(within(hand).getAllByRole("img")).toHaveLength(5);
      fireEvent.click(screen.getByRole("checkbox", { name: "Go alone" }));
      fireEvent.click(screen.getByRole("button", { name: /Order up/i }));
      expect(takeAction).not.toHaveBeenCalled();
      expect(screen.getByRole("status", { name: "Going alone" })).toHaveTextContent("You are going alone");
      act(() => vi.advanceTimersByTime(GOING_ALONE_NOTICE_MS));
      expect(takeAction).not.toHaveBeenCalled();
      act(() => vi.advanceTimersByTime(550));
      expect(takeAction).toHaveBeenCalledWith({
         type: "call",
         suit: "s",
         alone: true,
      });
   });

   it("lets the player pass and excludes the turned-down suit in round two", () => {
      board(fixture({ phase: "bidding2" }));
      expect(
         screen.queryByRole("button", { name: /Spades/i })
      ).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: /Hearts/i }));
      expect(takeAction).toHaveBeenCalledWith({
         type: "call",
         suit: "h",
         alone: false,
      });
      fireEvent.click(screen.getByRole("button", { name: "Pass" }));
      expect(takeAction).toHaveBeenLastCalledWith({ type: "pass" });
   });

   it("allows only cards that follow suit, accounting for the left bower", () => {
      localStorage.setItem(
         "euchre.preferences.v1",
         JSON.stringify({ cardStyle: "classic" })
      );
      board(
         fixture({
            phase: "playing",
            trump: "s",
            maker: 0,
            hands: [["Js", "Jc", "Kc", "Ah"], [], [], []],
            trick: [
               { seat: 1, card: "Qc" },
               { seat: 2, card: "10c" },
               { seat: 3, card: "9c" },
            ],
         })
      );
      expect(screen.getByRole("status")).toHaveTextContent(
         "Your turn · Follow clubs."
      );
      const hand = within(screen.getByRole("region", { name: "Your hand" }));
      expect(
         hand.getByRole("button", { name: "Jack of clubs" })
      ).toBeDisabled();
      expect(
         hand.getByRole("button", { name: "Ace of hearts" })
      ).toBeDisabled();
      const leftBower = hand.getByRole("button", { name: "Jack of clubs" });
      expect(leftBower).toHaveAccessibleDescription(
         "Left bower · spades trump"
      );
      expect(
         leftBower.querySelector('[data-trump-suit="s"]')
      ).toBeInTheDocument();
      expect(
         hand
            .getByRole("button", { name: "Jack of spades" })
            .querySelector('[data-trump-suit="s"]')
      ).toBeInTheDocument();
      expect(
         hand
            .getByRole("button", { name: "King of clubs" })
            .querySelector("[data-trump-suit]")
      ).not.toBeInTheDocument();
      expect(hand.queryByText("Left bower")).not.toBeInTheDocument();
      fireEvent.click(hand.getByRole("button", { name: "King of clubs" }));
      expect(takeAction).toHaveBeenCalledWith({ type: "play", card: "Kc" });
   });

   it("makes all six cards available when the dealer must discard", () => {
      vi.useFakeTimers();
      board(
         fixture({
            phase: "discard",
            dealer: 0,
            trump: "s",
            maker: 1,
            hands: [["9c", "10c", "Jc", "Qd", "Kh", "As"], [], [], []],
         })
      );
      expect(screen.getByRole("status")).toHaveTextContent(
         "Choose a card to discard."
      );
      const hand = within(screen.getByRole("region", { name: "Your hand" }));
      expect(hand.getAllByRole("button")).toHaveLength(6);
      expect(
         hand
            .getAllByRole("button")
            .every((button) => !button.hasAttribute("disabled"))
      ).toBe(true);
      fireEvent.click(hand.getByRole("button", { name: "Ace of spades" }));
      expect(takeAction).not.toHaveBeenCalled();
      act(() => vi.advanceTimersByTime(400));
      expect(takeAction).toHaveBeenCalledWith({ type: "discard", card: "As" });
   });

   it("shows current match details and closes with Escape or a click outside", () => {
      board(
         fixture({
            handNumber: 2,
            scores: [2, 0],
            results: [
               {
                  hand: 1,
                  maker: 0,
                  trump: "h",
                  alone: false,
                  tricks: [5, 0],
                  points: [2, 0],
                  scores: [2, 0],
               },
            ],
         })
      );
      const trigger = screen.getByRole("button", { name: "Match details" });
      fireEvent.click(trigger);
      const panel = screen.getByRole("region", { name: "Match details" });
      expect(within(panel).getByText("Us 2 · Them 0")).toBeInTheDocument();
      expect(within(panel).getByText("2")).toBeInTheDocument();
      fireEvent.keyDown(document, { key: "Escape" });
      expect(trigger).toHaveFocus();
      expect(trigger).toHaveAttribute("aria-expanded", "false");
      fireEvent.click(trigger);
      fireEvent.pointerDown(document.body);
      expect(
         screen.queryByRole("region", { name: "Match details" })
      ).not.toBeInTheDocument();
   });

   it("pauses a pending bot action while match details are expanded and reuses one worker", () => {
      vi.useFakeTimers();
      const view = board(fixture({ turn: 1 }));
      expect(workers).toHaveLength(1);
      act(() => workers[0].onmessage?.({ data: { action: { type: "pass" } } }));
      fireEvent.click(screen.getByRole("button", { name: "Match details" }));
      act(() => vi.advanceTimersByTime(1500));
      expect(takeAction).not.toHaveBeenCalled();
      expect(workers).toHaveLength(1);
      expect(workers[0].terminate).not.toHaveBeenCalled();
      fireEvent.pointerDown(document.body);
      expect(workers).toHaveLength(1);
      expect(workers[0].postMessage).toHaveBeenCalledTimes(2);
      act(() =>
         workers[0].onmessage?.({ data: { action: { type: "pass" } } })
      );
      act(() => vi.advanceTimersByTime(1500));
      expect(screen.getByText("Passed")).toBeInTheDocument();
      expect(takeAction).not.toHaveBeenCalled();
      act(() => vi.advanceTimersByTime(1250));
      expect(takeAction).toHaveBeenCalledWith({ type: "pass" });
      view.unmount();
      expect(workers[0].terminate).toHaveBeenCalledOnce();
   });

   it("prompts the dealer to discard even when sitting out on partner's lone order-up", () => {
      const game = fixture({
         phase: "discard",
         dealer: 0,
         turn: 0,
         maker: 2,
         alone: true,
         sittingOut: 0,
         trump: "s",
         hands: [
            ["As", "Ks", "Qs", "10s", "9s", "Ah"],
            ["9h", "10h", "Jh", "Qh", "Kh"],
            ["Js", "Jc", "Ac", "Kc", "Qc"],
            ["9d", "10d", "Jd", "Qd", "Kd"],
         ],
      });
      board(game);
      expect(
         screen.getAllByText("Choose a card to discard.").length
      ).toBeGreaterThan(0);
      expect(
         screen.queryByText("Your partner is playing alone.")
      ).not.toBeInTheDocument();
   });
});

describe("SpectatorsBox integration in GamePage", () => {
   function stubViewport(mobile: boolean) {
      vi.stubGlobal(
         "matchMedia",
         vi.fn(() => ({
            matches: mobile,
            media: "(max-width: 768px)",
            onchange: null,
            addEventListener: vi.fn(),
            removeEventListener: vi.fn(),
            addListener: vi.fn(),
            removeListener: vi.fn(),
            dispatchEvent: vi.fn(),
         }))
      );
   }

   const onlineBase = (): Omit<OnlineGame, "game"> => ({
      act: takeAction,
      saved: true,
      error: "",
      isHost: false,
      disabled: false,
      onRematch: vi.fn(),
      onLobby: vi.fn(),
      onLeave: vi.fn(),
   });

   it("stays hidden in solo games and when no spectators are watching", () => {
      stubViewport(false);
      const solo = board(fixture());
      expect(
         solo.container.querySelector(".spectators-box")
      ).not.toBeInTheDocument();
      solo.unmount();

      const emptyOnline = board(fixture(), {
         ...onlineBase(),
         spectators: { users: [], guestCount: 0 },
      });
      expect(
         emptyOnline.container.querySelector(".spectators-box")
      ).not.toBeInTheDocument();
   });

   it("stays hidden on mobile viewports even when spectators are watching", () => {
      stubViewport(true);
      const view = board(fixture(), {
         ...onlineBase(),
         spectators: {
            users: [{ name: "Alice", icon: "cat", you: false }],
            guestCount: 1,
         },
      });
      expect(
         view.container.querySelector(".spectators-box")
      ).not.toBeInTheDocument();
   });

   it("stays mutually exclusive with MatchInfo and does not pause gameplay", () => {
      stubViewport(false);
      board(fixture(), {
         ...onlineBase(),
         spectators: {
            users: [{ name: "Alice", icon: "cat", you: false }],
            guestCount: 1,
         },
      });
      const specTrigger = screen.getByRole("button", {
         name: "2 spectators watching",
      });
      const matchTrigger = screen.getByRole("button", {
         name: "Match details",
      });

      fireEvent.click(specTrigger);
      expect(
         screen.getByRole("region", { name: "Watching (2)" })
      ).toBeVisible();
      expect(screen.getByRole("main")).toHaveAttribute(
         "data-opening-paused",
         "false"
      );

      fireEvent.click(matchTrigger);
      expect(
         screen.getByRole("region", { name: "Match details" })
      ).toBeVisible();
      expect(
         screen.queryByRole("region", { name: "Watching (2)" })
      ).not.toBeInTheDocument();
      expect(screen.getByRole("main")).toHaveAttribute(
         "data-opening-paused",
         "true"
      );

      fireEvent.click(specTrigger);
      expect(
         screen.getByRole("region", { name: "Watching (2)" })
      ).toBeVisible();
      expect(
         screen.queryByRole("region", { name: "Match details" })
      ).not.toBeInTheDocument();
      expect(screen.getByRole("main")).toHaveAttribute(
         "data-opening-paused",
         "false"
      );
   });

   it.each(["round_complete", "game_over"] as const)(
      "closes SpectatorsBox when %s modal opens so Escape does not steal focus",
      (nextPhase) => {
         stubViewport(false);
         const initial = fixture({ phase: "playing", trump: "s", maker: 0 });
         const view = board(initial, {
            ...onlineBase(),
            spectators: {
               users: [{ name: "Alice", icon: "cat", you: false }],
               guestCount: 1,
            },
         });
         const specTrigger = screen.getByRole("button", {
            name: "2 spectators watching",
         });
         fireEvent.click(specTrigger);
         expect(
            screen.getByRole("region", { name: "Watching (2)" })
         ).toBeVisible();

         view.update({
            ...initial,
            phase: nextPhase,
            scores: nextPhase === "game_over" ? [10, 4] : [2, 0],
            message: nextPhase === "game_over" ? "Game Complete" : "Hand Complete",
         });

         expect(
            screen.queryByRole("region", { name: "Watching (2)" })
         ).not.toBeInTheDocument();
         expect(specTrigger).toHaveAttribute("aria-expanded", "false");
         const dialog = screen.getByRole("dialog");
         expect(dialog).toBeVisible();

         fireEvent.keyDown(document, { key: "Escape" });
         expect(specTrigger).not.toHaveFocus();
      }
   );
});

describe("Spectator UX regressions", () => {
   const spectatorOnline = (): Omit<OnlineGame, "game"> => ({
      spectating: true,
      act: takeAction,
      saved: true,
      error: "",
      isHost: false,
      disabled: false,
      onRematch: vi.fn(),
      onLobby: vi.fn(),
      onLeave: vi.fn(),
   });

   const redactAll = (game: Game): Game => ({
      ...game,
      spectating: true,
      hands: game.hands.map((hand) =>
         Array(hand.length).fill(null)
      ) as unknown as Game["hands"],
      kitty: [],
   });

   it("announces Seat 0's name rather than 'You are dealing…' while spectating a Seat 0 deal", () => {
      vi.useFakeTimers();
      const game = redactAll(
         fixture({
            playerName: "Alice",
            dealer: 0,
            turn: 1,
            passes: 0,
            seatNames: ["Alice", "Bob", "Carol", "Dan"],
            teamNames: ["Team 1", "Team 2"],
         })
      );
      board(game, spectatorOnline());
      expect(screen.getByRole("status")).toHaveTextContent("Alice is dealing…");
      expect(screen.queryByText("You are dealing…")).not.toBeInTheDocument();
      expect(document.querySelector(".phase-hint")).toHaveTextContent(
         "Alice is dealing…"
      );
   });

   it("keeps 'You are dealing…' for the local Seat 0 dealer when not spectating", () => {
      vi.useFakeTimers();
      board(fixture({ dealer: 0, turn: 1, passes: 0 }));
      expect(screen.getByRole("status")).toHaveTextContent("You are dealing…");
   });

   it("uses custom team names in MatchInfo context and tricks instead of hardcoded Us / Them", () => {
      const game = redactAll(
         fixture({
            playerName: "Alice",
            phase: "playing",
            trump: "h",
            maker: 0,
            scores: [4, 2],
            tricks: [3, 1],
            seatNames: ["Alice", "Bob", "Carol", "Dan"],
            teamNames: ["Team 1", "Team 2"],
         })
      );
      board(game, spectatorOnline());
      const trigger = screen.getByRole("button", { name: "Match details" });
      expect(trigger).toHaveAccessibleDescription(
         "Hand 1. Team 1 4, Team 2 2. hearts trump, Alice called. Tricks Team 1 3, Team 2 1."
      );
      fireEvent.click(trigger);
      const panel = screen.getByRole("region", { name: "Match details" });
      expect(within(panel).getByText("Team 1 4 · Team 2 2")).toBeInTheDocument();
      expect(within(panel).getByText("Team 1 3 · Team 2 1")).toBeInTheDocument();
      expect(within(panel).queryByText(/\b(Us|Them)\b/)).not.toBeInTheDocument();
   });

   it("shows Seat 0 bid toast, flies upcard pickup to Seat 0, and flies Seat 0's discard back to kitty for spectators", () => {
      vi.useFakeTimers();
      const base: Game = {
         ...newGame("easy", "Alice", () => 0.84),
         spectating: true,
         dealer: 0,
         turn: 0,
         passes: 1,
         seatNames: ["Alice", "Bob", "Carol", "Dan"],
         teamNames: ["Team 1", "Team 2"],
      };
      const view = board(redactAll(base), spectatorOnline());
      const passed = applyAction(base, { type: "pass" });
      view.update(redactAll(passed));
      expect(
         view.container.querySelector(".seat-0 .bid-toast")
      ).toHaveTextContent("Passed");
      act(() => vi.advanceTimersByTime(1250));
      expect(
         view.container.querySelector(".seat-0 .bid-toast")
      ).not.toBeInTheDocument();

      const ordered = applyAction(passed, {
         type: "call",
         suit: suitOf(passed.upCard),
         alone: false,
      });
      const discarded = applyAction(ordered, {
         type: "discard",
         card: ordered.hands[0][0],
      });
      view.update(redactAll(ordered));
      view.update(redactAll(discarded));
      expect(
         view.container.querySelector(".seat-1 .bid-toast")
      ).toHaveTextContent("Ordered Up");
      act(() => vi.advanceTimersByTime(1250));
      expect(document.querySelector(".opening-flight")).toBeInTheDocument();
      expect(document.querySelector(".kitty-picking-up")).toBeInTheDocument();
      act(() => vi.advanceTimersByTime(550));
      expect(document.querySelector(".opening-flight img")).toHaveAttribute(
         "src",
         "/cards/back.svg"
      );
      expect(
         document.querySelector(".opening-flight .euchre-card")
      ).not.toBeInTheDocument();
      act(() => vi.advanceTimersByTime(400));
      expect(document.querySelector(".opening-flight")).not.toBeInTheDocument();
   });

   it("anchors Seat 0's hidden hand at the bottom on mobile viewports during bidding and discard", () => {
      const css = readFileSync(
         path.resolve(__dirname, "../styles/game-board.css"),
         "utf8"
      );
      const mobileStart = css.indexOf("@media (max-width: 768px)");
      expect(mobileStart).toBeGreaterThan(-1);
      const mobileCss = css.slice(mobileStart);
      expect(mobileCss).toMatch(
         /\.seat-0\s+\.hidden-hand\s*\{[^}]*top:\s*auto;[^}]*bottom:\s*64px;/
      );
      expect(mobileCss).not.toMatch(/\.seat-0\s+\.deal-mini-hand\s*\{/);
   });

   it("omits deal-mini-hand on Seat 0 when spectating a deal while keeping it for seated players", () => {
      vi.useFakeTimers();
      const spectatorView = board(
         redactAll(
            fixture({
               dealer: 3,
               turn: 0,
               passes: 0,
               seatNames: ["Alice", "Bob", "Carol", "Dan"],
               teamNames: ["Team 1", "Team 2"],
            })
         ),
         spectatorOnline()
      );
      const seat0Hand = spectatorView.container.querySelector(
         ".seat-0 .hidden-hand"
      );
      expect(seat0Hand).toBeInTheDocument();
      expect(seat0Hand).not.toHaveClass("deal-mini-hand");
      expect(
         spectatorView.container.querySelectorAll(".seat-0 .deal-hidden-card")
      ).toHaveLength(5);
      expect(
         spectatorView.container.querySelectorAll(".deal-mini-hand")
      ).toHaveLength(3);
      act(() => vi.advanceTimersByTime(OPENING_DEAL_MS));
      expect(
         spectatorView.container.querySelector(".seat-0 .hidden-hand")
      ).toBeInTheDocument();
      expect(
         spectatorView.container.querySelector(".seat-0 .deal-mini-hand")
      ).not.toBeInTheDocument();
      spectatorView.unmount();

      const seatedView = board(fixture({ dealer: 3, turn: 0, passes: 0 }));
      expect(
         seatedView.container.querySelector(".seat-0 .hidden-hand")
      ).toHaveClass("deal-mini-hand");
      expect(
         seatedView.container.querySelectorAll(".deal-mini-hand")
      ).toHaveLength(4);
   });

   it("keeps desktop .team-scoreboard-you out of Row 1 intrinsic sizing while allowing spectator Seat 0 hidden hands to expand Row 1", () => {
      const css = readFileSync(
         path.resolve(__dirname, "../styles/game-board.css"),
         "utf8"
      );
      const mobileStart = css.indexOf("@media (max-width: 768px)");
      const laptopMedia = "@media (min-width: 769px) and (max-height: 990px)";
      const laptopStart = css.indexOf(laptopMedia);
      expect(mobileStart).toBeGreaterThan(-1);
      expect(laptopStart).toBeGreaterThan(mobileStart);
      const baseCss = css.slice(0, mobileStart);
      const mobileCss = css.slice(mobileStart, laptopStart);
      const laptopCss = css.slice(laptopStart);
      expect(baseCss).toMatch(
         /\.team-scoreboard-you\s*\{[^}]*position:\s*absolute;[^}]*grid-area:\s*1\s*\/\s*1\s*\/\s*2\s*\/\s*2;[^}]*align-self:\s*center;[^}]*justify-self:\s*center;[^}]*left:\s*auto;/
      );
      expect(baseCss).toMatch(
         /\.player-area\s*\{[^}]*position:\s*relative;[^}]*grid-template-rows:\s*minmax\(72px,\s*auto\)\s+auto;/
      );
      expect(laptopCss).toMatch(
         /\.player-area\s*\{[^}]*grid-template-rows:\s*minmax\(clamp\(44px,\s*calc\(4px \+ 6\.3dvh\),\s*72px\),\s*auto\)\s+auto;/
      );
      expect(mobileCss).toMatch(
         /\.team-scoreboard-you\s*\{[^}]*top:\s*auto;[^}]*bottom:\s*20px;[^}]*left:\s*calc\(50% - var\(--mobile-side-offset\)\);[^}]*transform:\s*translateX\(-50%\);/
      );
   });

   it.each(["bidding1", "discard", "playing", "round_complete"] as const)(
      "suppresses inactivity nudge and turn indicator for spectators during Seat 0's %s",
      (phase) => {
         vi.useFakeTimers();
         accountUser = {
            id: "spectator-user",
            username: "Viewer",
            turn_sound: { euchre: true },
         } as unknown as ReturnType<typeof useAuth>["user"];
         const baseGame = fixture({
            phase,
            turn: 0,
            trump: phase === "bidding1" ? null : "s",
            maker: phase === "bidding1" ? null : 0,
            nextHandReady:
               phase === "round_complete"
                  ? [false, true, true, true]
                  : undefined,
            seatNames: ["Alice", "Bob", "Carol", "Dan"],
            teamNames: ["Team 1", "Team 2"],
         });

         const spectatorView = board(redactAll(baseGame), spectatorOnline());
         expect(turnSoundPlay).not.toHaveBeenCalled();
         act(() => vi.advanceTimersByTime(15000));
         expect(sound.play).not.toHaveBeenCalledWith("notification");
         expect(
            spectatorView.container.querySelector("main")
         ).not.toHaveClass("inactivity-shake");
         spectatorView.unmount();

         const seatedView = board(baseGame, {
            act: vi.fn(),
            saved: true,
            error: "",
            isHost: false,
            disabled: false,
            onRematch: vi.fn(),
            onLobby: vi.fn(),
            onLeave: vi.fn(),
         });
         if (phase === "round_complete") {
            expect(turnSoundPlay).not.toHaveBeenCalled();
         } else {
            expect(turnSoundPlay).toHaveBeenCalledOnce();
         }
         act(() => vi.advanceTimersByTime(15000));
         expect(sound.play).toHaveBeenCalledWith("notification");
         expect(seatedView.container.querySelector("main")).toHaveClass(
            "inactivity-shake"
         );
      }
   );
});
