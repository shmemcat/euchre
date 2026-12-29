import { useRef } from "react";
import { render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { PreferencesProvider } from "@/context/PreferencesContext";
import { OpeningMotion } from "./OpeningMotion";
import type { OpeningStep } from "@/hooks/useOpeningSequence";

const sound = vi.hoisted(() => ({ play: vi.fn() }));
vi.mock("@/context/SoundContext", () => ({ useSound: () => sound }));

const originalAnimate = Element.prototype.animate;
const originalGetBoundingClientRect = Element.prototype.getBoundingClientRect;

function rect(x: number, y: number, width: number, height: number): DOMRect {
   return {
      x,
      y,
      left: x,
      top: y,
      right: x + width,
      bottom: y + height,
      width,
      height,
      toJSON: () => ({}),
   };
}

afterEach(() => {
   Element.prototype.animate = originalAnimate;
   Element.prototype.getBoundingClientRect = originalGetBoundingClientRect;
   sound.play.mockReset();
});

function Board({
   step,
   spectating,
}: {
   step: OpeningStep | null;
   spectating: boolean;
}) {
   const board = useRef<HTMLDivElement>(null);
   return (
      <PreferencesProvider>
         <div ref={board}>
            <div className="upcard-stack" />
            <div className="seat-0">
               <div className="player-seat-card" />
               <div className="hidden-hand" />
            </div>
            <OpeningMotion
               step={step}
               board={board}
               paused={false}
               spectating={spectating}
            />
         </div>
      </PreferencesProvider>
   );
}

describe("OpeningMotion for spectators", () => {
   it("animates Seat 0 upcard pickup toward .seat-0 .hidden-hand instead of stranding an unpositioned flight", () => {
      const animate = vi.fn(
         () =>
            ({
               pause: vi.fn(),
               play: vi.fn(),
               cancel: vi.fn(),
            } as unknown as Animation)
      );
      Element.prototype.animate = animate;
      Element.prototype.getBoundingClientRect = function (this: Element) {
         if (this.classList.contains("upcard-stack"))
            return rect(200, 180, 90, 126);
         if (this.classList.contains("hidden-hand"))
            return rect(180, 420, 95, 55);
         return rect(0, 0, 0, 0);
      };

      const view = render(<Board spectating step={null} />);
      view.rerender(
         <Board
            spectating
            step={{
               kind: "pickup",
               duration: 550,
               seat: 0,
               card: "As",
               suit: "s",
            }}
         />
      );

      const flight = document.querySelector<HTMLElement>(".opening-flight");
      expect(flight).toBeInTheDocument();
      expect(flight?.style.left).toBe("200px");
      expect(flight?.style.top).toBe("180px");
      expect(flight?.style.width).toBe("90px");
      expect(flight?.style.height).toBe("126px");
      expect(animate).toHaveBeenCalledOnce();
      expect(animate.mock.calls[0][0]).toEqual([
         { opacity: 1, transform: "translate(0, 0) scale(1)" },
         {
            opacity: 0,
            transform: "translate(-17.5px, 204.5px) scale(0.65) rotate(0deg)",
         },
      ]);
      expect(sound.play).toHaveBeenCalledExactlyOnceWith("play");
   });

   it("animates Seat 0 discard as a face-down card back from .seat-0 .hidden-hand when spectating", () => {
      const animate = vi.fn(
         () =>
            ({
               pause: vi.fn(),
               play: vi.fn(),
               cancel: vi.fn(),
            } as unknown as Animation)
      );
      Element.prototype.animate = animate;
      Element.prototype.getBoundingClientRect = function (this: Element) {
         if (this.classList.contains("upcard-stack"))
            return rect(200, 180, 90, 126);
         if (this.classList.contains("hidden-hand"))
            return rect(180, 420, 95, 55);
         return rect(0, 0, 0, 0);
      };

      const view = render(<Board spectating step={null} />);
      view.rerender(
         <Board
            spectating
            step={{
               kind: "discard",
               duration: 400,
               seat: 0,
               card: null,
            }}
         />
      );

      const flight = document.querySelector<HTMLElement>(".opening-flight");
      expect(flight).toBeInTheDocument();
      expect(flight?.querySelector("img")).toHaveAttribute(
         "src",
         "/cards/back.svg"
      );
      expect(flight?.style.width).toBe("52px");
      expect(flight?.style.height).toBe("73px");
      expect(animate).toHaveBeenCalledOnce();
      expect(animate.mock.calls[0][0]).toEqual([
         { opacity: 1, transform: "translate(0, 0) scale(1)" },
         {
            opacity: 0,
            transform: "translate(17.5px, -204.5px) scale(0.7) rotate(0deg)",
         },
      ]);
      expect(sound.play).toHaveBeenCalledExactlyOnceWith("play");
   });

   it("does not fly a portal discard for local Seat 0 when not spectating", () => {
      const view = render(<Board spectating={false} step={null} />);
      view.rerender(
         <Board
            spectating={false}
            step={{
               kind: "discard",
               duration: 400,
               seat: 0,
               card: "9c",
            }}
         />
      );
      expect(document.querySelector(".opening-flight")).not.toBeInTheDocument();
      expect(sound.play).not.toHaveBeenCalled();
   });
});
