import { useEffect, useRef, useState } from "react";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import { faUser } from "@fortawesome/pro-solid-svg-icons";
import type { SpectatorSummary } from "@/context/MultiplayerContext";
import { getProfileIcon } from "../lib/profileIcons";

const MOBILE_MEDIA_QUERY = "(max-width: 768px)";

function matchesMobileViewport(): boolean {
   if (
      typeof window === "undefined" ||
      typeof window.matchMedia !== "function"
   ) {
      return false;
   }
   return window.matchMedia(MOBILE_MEDIA_QUERY).matches;
}

function SpectatorEyeIcon({ className }: { className?: string }) {
   return (
      <svg
         viewBox="0 0 24 24"
         fill="currentColor"
         aria-hidden="true"
         className={className}
      >
         <path
            fillRule="evenodd"
            d="M12 4.75C6.5 4.75 2.2 8.2 0.8 11.55C0.65 11.84 0.65 12.16 0.8 12.45C2.2 15.8 6.5 19.25 12 19.25C17.5 19.25 21.8 15.8 23.2 12.45C23.35 12.16 23.35 11.84 23.2 11.55C21.8 8.2 17.5 4.75 12 4.75ZM12 6.8A5.2 5.2 0 1 0 12 17.2A5.2 5.2 0 1 0 12 6.8ZM11.65 8.82A3.2 3.2 0 1 1 8.82 11.65A2 2 0 0 0 11.65 8.82Z"
         />
      </svg>
   );
}

type Props = {
   spectators?: SpectatorSummary;
   open: boolean;
   onOpenChange: (open: boolean) => void;
};

export function SpectatorsBox({ spectators, open, onOpenChange }: Props) {
   const wrap = useRef<HTMLDivElement>(null);
   const trigger = useRef<HTMLButtonElement>(null);
   const [isMobile, setIsMobile] = useState(matchesMobileViewport);

   useEffect(() => {
      if (
         typeof window === "undefined" ||
         typeof window.matchMedia !== "function"
      ) {
         return;
      }
      const media = window.matchMedia(MOBILE_MEDIA_QUERY);
      setIsMobile(media.matches);
      const handleChange = (event: MediaQueryListEvent) => {
         setIsMobile(event.matches);
      };
      if (typeof media.addEventListener === "function") {
         media.addEventListener("change", handleChange);
         return () => media.removeEventListener("change", handleChange);
      }
      media.addListener(handleChange);
      return () => media.removeListener(handleChange);
   }, []);

   const users = spectators?.users ?? [];
   const guestCount = spectators?.guestCount ?? 0;
   const total = users.length + guestCount;
   const visible = !isMobile && total > 0;

   useEffect(() => {
      if (open && !visible) onOpenChange(false);
   }, [open, visible, onOpenChange]);

   useEffect(() => {
      if (!open || !visible) return;
      const outside = (event: PointerEvent) => {
         if (!wrap.current?.contains(event.target as Node)) onOpenChange(false);
      };
      const escape = (event: KeyboardEvent) => {
         if (event.key === "Escape") {
            onOpenChange(false);
            trigger.current?.focus();
         }
      };
      document.addEventListener("pointerdown", outside);
      document.addEventListener("keydown", escape);
      return () => {
         document.removeEventListener("pointerdown", outside);
         document.removeEventListener("keydown", escape);
      };
   }, [open, visible, onOpenChange]);

   if (!visible) return null;

   const ariaLabel =
      total === 1 ? "1 spectator watching" : `${total} spectators watching`;

   return (
      <div className="spectators-box" ref={wrap}>
         <button
            ref={trigger}
            type="button"
            className="spectators-toggle"
            aria-label={ariaLabel}
            aria-expanded={open}
            aria-controls="spectators-panel"
            title={`Watching (${total})`}
            onClick={() => onOpenChange(!open)}
         >
            <SpectatorEyeIcon className="spectators-eye-icon" />
            <span className="spectators-toggle-label spectators-toggle-count">
               {total}
            </span>
         </button>
         {open && (
            <section
               id="spectators-panel"
               className="spectators-panel"
               aria-label={`Watching (${total})`}
            >
               <div className="spectators-panel-heading">
                  <SpectatorEyeIcon className="spectators-eye-icon" />
                  <h2>Watching ({total})</h2>
               </div>
               <ul className="spectators-list">
                  {users.map((spec, index) => (
                     <li
                        key={`${spec.name}-${spec.you ? "you" : index}`}
                        className="spectator-row"
                     >
                        <span className="spectator-icon" aria-hidden="true">
                           <FontAwesomeIcon icon={getProfileIcon(spec.icon)} />
                        </span>
                        <span className="spectator-name">{spec.name}</span>
                        {spec.you && (
                           <span className="spectator-you-badge">you</span>
                        )}
                     </li>
                  ))}
                  {guestCount > 0 && (
                     <li className="spectator-row spectator-row-guest">
                        <span className="spectator-icon" aria-hidden="true">
                           <FontAwesomeIcon icon={faUser} />
                        </span>
                        <span className="spectator-name">
                           {guestCount === 1
                              ? "1 guest"
                              : `${guestCount} guests`}
                        </span>
                     </li>
                  )}
               </ul>
            </section>
         )}
      </div>
   );
}
