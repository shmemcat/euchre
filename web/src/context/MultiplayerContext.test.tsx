import {
   act,
   render,
   screen,
   fireEvent,
   waitFor,
} from "@testing-library/react";
import { Link, MemoryRouter } from "react-router-dom";
import { beforeEach, expect, it, vi } from "vitest";
import { MultiplayerProvider, useMultiplayer } from "./MultiplayerContext";
import { MultiplayerPresence } from "@/components/MultiplayerPresence";

const mocks = vi.hoisted(() => ({
   io: vi.fn(),
   auth: { user: null as null | { id: string }, loading: false },
   session: vi.fn(),
}));
vi.mock("socket.io-client", () => ({ io: mocks.io }));
vi.mock("./AuthContext", () => ({ useAuth: () => mocks.auth }));
vi.mock("@/lib/account", () => ({
   accountApiBase: () => "/api/account",
   createAccountClient: () => ({ session: mocks.session }),
}));

class FakeSocket {
   connected = false;
   active = true;
   handlers: Record<string, (...args: any[]) => void> = {};
   on = (name: string, handler: (...args: any[]) => void) => {
      this.handlers[name] = handler;
      return this;
   };
   connect = vi.fn();
   disconnect = vi.fn(() => {
      this.connected = false;
   });
   timeout = () => this;
   emit = vi.fn(
      (_event: string, data: any, callback: (...args: any[]) => void) =>
         callback(
            null,
            data.type === "create"
               ? { ok: true, code: "ABC234", token: "private-seat" }
               : { ok: true }
         )
   );
   ready() {
      this.connected = true;
      this.handlers.connect();
   }
}
let clients: FakeSocket[];
function Probe() {
   const multi = useMultiplayer();
   return (
      <>
         <span>{multi.connected ? "Online" : "Offline"}</span>
         <span>{multi.resumeCode}</span>
         <span>{multi.error}</span>
         <button
            onClick={() =>
               void multi.command({ type: "create", name: "Guest" })
            }
         >
            Create
         </button>
      </>
   );
}
beforeEach(() => {
   window.history.replaceState(null, "", "/game/multi-play/ABC234");
   clients = [];
   mocks.auth = { user: null, loading: false };
   mocks.session.mockResolvedValue({ csrf_token: "csrf" });
   mocks.io.mockReset().mockImplementation(() => {
      const client = new FakeSocket();
      clients.push(client);
      return client;
   });
});

it("does not open a socket eagerly on non-multiplayer routes like Play, Home, Rules, or Solo Play", () => {
   for (const path of [
      "/",
      "/play",
      "/rules",
      "/game/single-play",
      "/leaderboard",
      "/about",
      "/game/join",
   ]) {
      window.history.replaceState(null, "", path);
      localStorage.setItem(
         "euchre.multiplayer.v1:guest",
         JSON.stringify({ code: "ABC234", token: "old-seat" })
      );
      const { unmount } = render(
         <MultiplayerProvider>
            <Probe />
         </MultiplayerProvider>
      );
      expect(mocks.io).not.toHaveBeenCalled();
      expect(clients).toHaveLength(0);
      unmount();
   }
});

it("connects lazily on demand from /play for watch/leave/unwatch and disconnects after unwatch", async () => {
   window.history.replaceState(null, "", "/play");
   localStorage.setItem(
      "euchre.multiplayer.v1:guest",
      JSON.stringify({ code: "ABC234", token: "old-seat" })
   );
   let runCommand!: ReturnType<typeof useMultiplayer>["command"];
   function ConcedeProbe() {
      const multi = useMultiplayer();
      runCommand = multi.command;
      return <span>{multi.connected ? "Online" : "Offline"}</span>;
   }
   render(
      <MultiplayerProvider>
         <ConcedeProbe />
      </MultiplayerProvider>
   );
   expect(mocks.io).not.toHaveBeenCalled();

   let watchPromise!: Promise<unknown>;
   act(() => {
      watchPromise = runCommand({
         type: "watch",
         code: "ABC234",
         token: "old-seat",
      });
   });
   expect(clients).toHaveLength(1);
   await act(async () => {
      clients[0].ready();
      await expect(watchPromise).resolves.toEqual({ ok: true });
   });
   // On /play, connecting must not auto-emit a duplicate watch for old-seat.
   expect(clients[0].emit).toHaveBeenCalledTimes(1);

   await act(async () => {
      await runCommand({ type: "leave", code: "ABC234" });
      await runCommand({ type: "unwatch", code: "ABC234" });
   });

   expect(clients[0].emit.mock.calls.map(([, payload]) => payload.type)).toEqual([
      "watch",
      "leave",
      "unwatch",
   ]);
   expect(clients[0].disconnect).toHaveBeenCalledOnce();
});

it("retains a socket while requested (e.g. CreateGame Online) and disconnects when leaving multiplayer routes", async () => {
   function RetainToggle() {
      const multi = useMultiplayer();
      return (
         <>
            <span>{multi.connected ? "Online" : "Offline"}</span>
            <Link to="/game/lobby/ABC234">ToLobby</Link>
            <Link to="/play">ToPlay</Link>
         </>
      );
   }
   render(
      <MemoryRouter initialEntries={["/play"]}>
         <MultiplayerProvider>
            <MultiplayerPresence />
            <RetainToggle />
         </MultiplayerProvider>
      </MemoryRouter>
   );
   expect(clients).toHaveLength(0);

   fireEvent.click(screen.getByRole("link", { name: "ToLobby" }));
   expect(clients).toHaveLength(1);
   act(() => clients[0].ready());
   expect(screen.getByText("Online")).toBeInTheDocument();

   fireEvent.click(screen.getByRole("link", { name: "ToPlay" }));
   await waitFor(() =>
      expect(clients[0].emit).toHaveBeenCalledWith(
         "command",
         expect.objectContaining({ type: "unwatch", code: "ABC234" }),
         expect.any(Function)
      )
   );
   await waitFor(() => expect(clients[0].disconnect).toHaveBeenCalledOnce());
});

it("rejects a pending lazy command when the server refuses with SERVER_BUSY", async () => {
   window.history.replaceState(null, "", "/play");
   let runCommand!: ReturnType<typeof useMultiplayer>["command"];
   function BusyProbe() {
      const multi = useMultiplayer();
      runCommand = multi.command;
      return <span>{multi.error}</span>;
   }
   render(
      <MultiplayerProvider>
         <BusyProbe />
      </MultiplayerProvider>
   );
   const pending = runCommand({ type: "create", name: "Guest" });
   expect(clients).toHaveLength(1);
   clients[0].active = false;
   act(() =>
      clients[0].handlers.connect_error({
         message: "The multiplayer service is busy. Please try again in a moment.",
         data: { code: "SERVER_BUSY" },
      })
   );
   await expect(pending).rejects.toThrow("busy");
   expect(
      screen.getByText(
         "The multiplayer service is busy. Please try again in a moment."
      )
   ).toBeInTheDocument();
});

it("waits for the account session before opening a multiplayer connection", async () => {
   mocks.auth.loading = true;
   const view = render(
      <MultiplayerProvider>
         <Probe />
      </MultiplayerProvider>
   );
   expect(mocks.io).not.toHaveBeenCalled();
   mocks.auth.loading = false;
   view.rerender(
      <MultiplayerProvider>
         <Probe />
      </MultiplayerProvider>
   );
   expect(clients).toHaveLength(1);
   expect(mocks.io).toHaveBeenCalledWith(
      "/euchre",
      expect.objectContaining({ path: "/euchre/socket.io" })
   );
   act(() => clients[0].ready());
   expect(screen.getByText("Online")).toBeInTheDocument();
});

it("shows a reload requirement without retrying an incompatible server", () => {
   render(
      <MultiplayerProvider>
         <Probe />
      </MultiplayerProvider>
   );
   act(() =>
      clients[0].handlers.connect_error({
         data: { code: "CLIENT_RELOAD_REQUIRED" },
      })
   );
   expect(
      screen.getByText(
         "This page has been updated. Please reload to reconnect."
      )
   ).toBeInTheDocument();
   expect(clients[0].disconnect).toHaveBeenCalledOnce();
   expect(clients[0].connect).toHaveBeenCalledOnce();
});

it("restores the same private seat after reconnecting without exposing it in the invitation", async () => {
   render(
      <MultiplayerProvider>
         <Probe />
      </MultiplayerProvider>
   );
   act(() => clients[0].ready());
   fireEvent.click(screen.getByRole("button", { name: "Create" }));
   await screen.findByText("ABC234");
   act(() => clients[0].handlers.disconnect());
   expect(screen.getByText("Offline")).toBeInTheDocument();
   act(() => clients[0].ready());
   await waitFor(() =>
      expect(clients[0].emit).toHaveBeenLastCalledWith(
         "command",
         {
            type: "watch",
            code: "ABC234",
            token: "private-seat",
            utcOffsetMinutes: new Date().getTimezoneOffset(),
         },
         expect.any(Function)
      )
   );
});

it("separates seat credentials when the signed-in account changes", async () => {
   localStorage.setItem(
      "euchre.multiplayer.v1:guest",
      JSON.stringify({ code: "ABC234", token: "guest-seat" })
   );
   const view = render(
      <MultiplayerProvider>
         <Probe />
      </MultiplayerProvider>
   );
   mocks.auth.user = { id: "alice" };
   view.rerender(
      <MultiplayerProvider>
         <Probe />
      </MultiplayerProvider>
   );
   expect(clients[0].disconnect).toHaveBeenCalled();
   act(() => clients[1].ready());
   expect(clients[1].emit).not.toHaveBeenCalled();
   expect(screen.queryByText("ABC234")).not.toBeInTheDocument();
});

it("restores a sleeping phone using the same private membership and stops on unmount", async () => {
   const { unmount } = render(
      <MultiplayerProvider>
         <Probe />
      </MultiplayerProvider>
   );
   act(() => clients[0].ready());
   fireEvent.click(screen.getByRole("button", { name: "Create" }));
   await screen.findByText("ABC234");
   const client = clients[0];
   const visibility = vi
      .spyOn(document, "visibilityState", "get")
      .mockReturnValue("hidden");
   act(() => document.dispatchEvent(new Event("visibilitychange")));
   expect(client.disconnect).not.toHaveBeenCalled();
   visibility.mockReturnValue("visible");
   act(() => document.dispatchEvent(new Event("visibilitychange")));
   expect(client.disconnect).toHaveBeenCalledOnce();
   expect(client.connect).toHaveBeenCalledTimes(2);
   act(() => client.ready());
   await waitFor(() =>
      expect(client.emit).toHaveBeenLastCalledWith(
         "command",
         expect.objectContaining({
            type: "watch",
            code: "ABC234",
            token: "private-seat",
         }),
         expect.any(Function)
      )
   );
   unmount();
   act(() => window.dispatchEvent(new Event("online")));
   expect(client.connect).toHaveBeenCalledTimes(2);
});

it("reconnects using the URL route code from :games and prunes closed tables", async () => {
   window.history.replaceState(null, "", "/game/multi-play/second");
   localStorage.setItem(
      "euchre.multiplayer.v1:guest",
      JSON.stringify({ code: "FIRST", token: "first-token" })
   );
   localStorage.setItem(
      "euchre.multiplayer.v1:guest:games",
      JSON.stringify({
         FIRST: { code: "FIRST", token: "first-token" },
         SECOND: { code: "SECOND", token: "second-token" },
      })
   );
   render(
      <MultiplayerProvider>
         <Probe />
      </MultiplayerProvider>
   );
   act(() => clients[0].ready());
   await waitFor(() =>
      expect(clients[0].emit).toHaveBeenLastCalledWith(
         "command",
         expect.objectContaining({
            type: "watch",
            code: "SECOND",
            token: "second-token",
         }),
         expect.any(Function)
      )
   );
   act(() =>
      clients[0].handlers.state({
         lobby: { code: "SECOND", status: "closed" },
         game: null,
      })
   );
   const remaining = JSON.parse(
      localStorage.getItem("euchre.multiplayer.v1:guest:games") || "{}"
   );
   expect(remaining).not.toHaveProperty("SECOND");
   expect(remaining).toHaveProperty("FIRST");
});

it("preserves an explicit watch token over stale localStorage and normalizes lowercase unwatch", async () => {
   localStorage.setItem(
      "euchre.multiplayer.v1:guest:games",
      JSON.stringify({
         ABC234: { code: "ABC234", token: "stale-local-token" },
      })
   );
   function WatchProbe() {
      const multi = useMultiplayer();
      return (
         <>
            <span>{multi.lobby ? `Lobby:${multi.lobby.code}` : "NoLobby"}</span>
            <button
               onClick={() =>
                  void multi.command({
                     type: "watch",
                     code: "abc234",
                     token: "fresh-saved-token",
                  })
               }
            >
               WatchExplicit
            </button>
            <button
               onClick={() =>
                  void multi.command({
                     type: "watch",
                     code: "abc234",
                  })
               }
            >
               WatchStored
            </button>
            <button
               onClick={() =>
                  void multi.command({ type: "unwatch", code: "abc234" })
               }
            >
               UnwatchLower
            </button>
         </>
      );
   }
   render(
      <MultiplayerProvider>
         <WatchProbe />
      </MultiplayerProvider>
   );
   act(() => clients[0].ready());
   clients[0].emit.mockImplementation(
      (_event: string, data: any, callback: (...args: any[]) => void) =>
         callback(
            null,
            data.type === "watch"
               ? { ok: true, code: "ABC234", token: data.token }
               : { ok: true }
         )
   );

   fireEvent.click(screen.getByRole("button", { name: "WatchExplicit" }));
   await waitFor(() =>
      expect(clients[0].emit).toHaveBeenCalledWith(
         "command",
         expect.objectContaining({
            type: "watch",
            code: "ABC234",
            token: "fresh-saved-token",
         }),
         expect.any(Function)
      )
   );

   // Omitting token still falls back to stored membership (now updated to fresh-saved-token).
   fireEvent.click(screen.getByRole("button", { name: "WatchStored" }));
   await waitFor(() =>
      expect(clients[0].emit).toHaveBeenLastCalledWith(
         "command",
         expect.objectContaining({
            type: "watch",
            code: "ABC234",
            token: "fresh-saved-token",
         }),
         expect.any(Function)
      )
   );

   act(() =>
      clients[0].handlers.state({
         lobby: { code: "ABC234", status: "waiting" },
         game: null,
      })
   );
   expect(screen.getByText("Lobby:ABC234")).toBeInTheDocument();

   fireEvent.click(screen.getByRole("button", { name: "UnwatchLower" }));
   await waitFor(() =>
      expect(screen.getByText("NoLobby")).toBeInTheDocument()
   );
   expect(clients[0].emit).toHaveBeenLastCalledWith(
      "command",
      expect.objectContaining({
         type: "unwatch",
         code: "ABC234",
      }),
      expect.any(Function)
   );
});

it("clears lobby and game on unwatch while spectating or after leaving without clobbering a newer table", async () => {
   function SpectateProbe() {
      const multi = useMultiplayer();
      return (
         <>
            <span>{multi.lobby ? `Lobby:${multi.lobby.code}` : "NoLobby"}</span>
            <span>{multi.game ? "HasGame" : "NoGame"}</span>
            <button
               onClick={() =>
                  void multi.command({ type: "watch", code: "SPEC22" })
               }
            >
               WatchSpectate
            </button>
            <button
               onClick={() =>
                  void multi.command({ type: "unwatch", code: "spec22" })
               }
            >
               UnwatchSpectate
            </button>
            <button
               onClick={() =>
                  void multi.command({ type: "leave", code: "OWN111" })
               }
            >
               LeaveOwn
            </button>
            <button
               onClick={() =>
                  void multi.command({ type: "unwatch", code: "OWN111" })
               }
            >
               UnwatchOwn
            </button>
         </>
      );
   }
   localStorage.setItem(
      "euchre.multiplayer.v1:guest",
      JSON.stringify({ code: "OWN111", token: "own-token" })
   );
   window.history.replaceState(null, "", "/game/multi-play/SPEC22");
   render(
      <MultiplayerProvider>
         <SpectateProbe />
      </MultiplayerProvider>
   );
   act(() => clients[0].ready());
   clients[0].emit.mockImplementation(
      (_event: string, data: any, callback: (...args: any[]) => void) =>
         callback(
            null,
            data.type === "watch"
               ? { ok: true, code: data.code, token: null }
               : { ok: true }
         )
   );

   // Spectating receives token: null so active.current remains OWN111 (not SPEC22).
   fireEvent.click(screen.getByRole("button", { name: "WatchSpectate" }));
   await waitFor(() =>
      expect(clients[0].emit).toHaveBeenCalledWith(
         "command",
         expect.objectContaining({ type: "watch", code: "SPEC22" }),
         expect.any(Function)
      )
   );
   act(() =>
      clients[0].handlers.state({
         lobby: { code: "SPEC22", status: "playing" },
         game: { phase: "playing", spectating: true },
      })
   );
   expect(screen.getByText("Lobby:SPEC22")).toBeInTheDocument();
   expect(screen.getByText("HasGame")).toBeInTheDocument();

   // A late unwatch for the previous table OWN111 must not clear SPEC22's displayed state.
   fireEvent.click(screen.getByRole("button", { name: "UnwatchOwn" }));
   await waitFor(() =>
      expect(clients[0].emit).toHaveBeenLastCalledWith(
         "command",
         expect.objectContaining({ type: "unwatch", code: "OWN111" }),
         expect.any(Function)
      )
   );
   expect(screen.getByText("Lobby:SPEC22")).toBeInTheDocument();
   expect(screen.getByText("HasGame")).toBeInTheDocument();

   // Stopping spectating clears both lobby and game even though active.current was not SPEC22.
   fireEvent.click(screen.getByRole("button", { name: "UnwatchSpectate" }));
   await waitFor(() =>
      expect(screen.getByText("NoLobby")).toBeInTheDocument()
   );
   expect(screen.getByText("NoGame")).toBeInTheDocument();

   // After leaving a table (which clears active.current), unwatch still clears cached lobby/game.
   act(() =>
      clients[0].handlers.state({
         lobby: { code: "OWN111", status: "finished" },
         game: { phase: "game_over" },
      })
   );
   expect(screen.getByText("Lobby:OWN111")).toBeInTheDocument();
   fireEvent.click(screen.getByRole("button", { name: "LeaveOwn" }));
   await waitFor(() =>
      expect(clients[0].emit).toHaveBeenLastCalledWith(
         "command",
         expect.objectContaining({ type: "leave", code: "OWN111" }),
         expect.any(Function)
      )
   );
   fireEvent.click(screen.getByRole("button", { name: "UnwatchOwn" }));
   await waitFor(() =>
      expect(screen.getByText("NoLobby")).toBeInTheDocument()
   );
   expect(screen.getByText("NoGame")).toBeInTheDocument();
});
