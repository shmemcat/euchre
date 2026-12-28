import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { SpectatorsBox } from "./SpectatorsBox";
import type { SpectatorSummary } from "@/context/MultiplayerContext";

function mockMatchMedia(initialMatches: boolean) {
   let matches = initialMatches;
   const listeners = new Set<(event: MediaQueryListEvent) => void>();
   const mql = {
      get matches() {
         return matches;
      },
      media: "(max-width: 768px)",
      onchange: null,
      addEventListener: vi.fn(
         (_event: string, cb: (event: MediaQueryListEvent) => void) => {
            listeners.add(cb);
         }
      ),
      removeEventListener: vi.fn(
         (_event: string, cb: (event: MediaQueryListEvent) => void) => {
            listeners.delete(cb);
         }
      ),
      addListener: vi.fn(),
      removeListener: vi.fn(),
      dispatchEvent: vi.fn(),
   };
   vi.stubGlobal(
      "matchMedia",
      vi.fn(() => mql)
   );
   return {
      setMatches(next: boolean) {
         matches = next;
         listeners.forEach((cb) =>
            cb({ matches: next, media: mql.media } as MediaQueryListEvent)
         );
      },
   };
}

function Harness({ spectators }: { spectators?: SpectatorSummary }) {
   const [open, setOpen] = useState(false);
   return (
      <SpectatorsBox
         spectators={spectators}
         open={open}
         onOpenChange={setOpen}
      />
   );
}

afterEach(() => {
   vi.unstubAllGlobals();
});

describe("SpectatorsBox", () => {
   it("renders nothing when there are no spectators", () => {
      mockMatchMedia(false);
      const { container, rerender } = render(<Harness />);
      expect(container).toBeEmptyDOMElement();
      rerender(<Harness spectators={{ users: [], guestCount: 0 }} />);
      expect(container).toBeEmptyDOMElement();
   });

   it("renders nothing on mobile viewports and closes if resized to mobile", () => {
      const media = mockMatchMedia(true);
      const spectators: SpectatorSummary = {
         users: [{ name: "Alice", icon: "cat", you: false }],
         guestCount: 0,
      };
      const { container } = render(<Harness spectators={spectators} />);
      expect(container).toBeEmptyDOMElement();

      act(() => media.setMatches(false));
      const button = screen.getByRole("button", {
         name: "1 spectator watching",
      });
      expect(button).toBeVisible();
      fireEvent.click(button);
      expect(
         screen.getByRole("region", { name: "Watching (1)" })
      ).toBeVisible();

      act(() => media.setMatches(true));
      expect(container).toBeEmptyDOMElement();
   });

   it("shows the numeric count on the button even when 1 signed-in user is watching", () => {
      mockMatchMedia(false);
      render(
         <Harness
            spectators={{
               users: [{ name: "Alice", icon: "cat", you: false }],
               guestCount: 0,
            }}
         />
      );
      const trigger = screen.getByRole("button", {
         name: "1 spectator watching",
      });
      expect(trigger).toHaveTextContent("1");
      expect(trigger.querySelector("svg path")).toHaveAttribute(
         "fill-rule",
         "evenodd"
      );
   });

   it("shows numeric count and popover with profile icons, you badge, and guests without signed-out wording", () => {
      mockMatchMedia(false);
      render(
         <Harness
            spectators={{
               users: [
                  { name: "Sam", icon: "dragon", you: true },
                  { name: "Alice", icon: "cat", you: false },
               ],
               guestCount: 2,
            }}
         />
      );
      const trigger = screen.getByRole("button", {
         name: "4 spectators watching",
      });
      expect(trigger).toHaveTextContent("4");
      expect(trigger).toHaveAttribute("aria-expanded", "false");

      fireEvent.click(trigger);
      expect(trigger).toHaveAttribute("aria-expanded", "true");
      const panel = screen.getByRole("region", { name: "Watching (4)" });
      expect(
         within(panel).getByRole("heading", { name: "Watching (4)" })
      ).toBeVisible();

      const items = within(panel).getAllByRole("listitem");
      expect(items).toHaveLength(3);
      expect(items[0]).toHaveTextContent("Sam");
      expect(items[0]).toHaveTextContent("you");
      expect(items[0].querySelector("svg")).toHaveAttribute(
         "data-icon",
         "dragon"
      );
      expect(items[1]).toHaveTextContent("Alice");
      expect(items[1]).not.toHaveTextContent("you");
      expect(items[1].querySelector("svg")).toHaveAttribute("data-icon", "cat");
      expect(items[2]).toHaveTextContent("2 guests");
      expect(items[2].querySelector("svg")).toHaveAttribute(
         "data-icon",
         "user"
      );
      expect(panel.textContent?.toLowerCase()).not.toContain("signed out");

      fireEvent.keyDown(document, { key: "Escape" });
      expect(trigger).toHaveFocus();
      expect(
         screen.queryByRole("region", { name: "Watching (4)" })
      ).not.toBeInTheDocument();

      fireEvent.click(trigger);
      expect(
         screen.getByRole("region", { name: "Watching (4)" })
      ).toBeVisible();
      fireEvent.pointerDown(document.body);
      expect(
         screen.queryByRole("region", { name: "Watching (4)" })
      ).not.toBeInTheDocument();
   });

   it("uses singular guest label and numeric button label for a single guest", () => {
      mockMatchMedia(false);
      render(<Harness spectators={{ users: [], guestCount: 1 }} />);
      const trigger = screen.getByRole("button", {
         name: "1 spectator watching",
      });
      expect(trigger).toHaveTextContent("1");
      fireEvent.click(trigger);
      const panel = screen.getByRole("region", { name: "Watching (1)" });
      expect(within(panel).getByText("1 guest")).toBeVisible();
      expect(panel.textContent?.toLowerCase()).not.toContain("signed out");
   });
});
