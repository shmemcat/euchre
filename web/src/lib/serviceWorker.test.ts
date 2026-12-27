import { afterEach, describe, expect, it, vi } from "vitest";
import { registerServiceWorker } from "./serviceWorker";

const originalServiceWorker = Object.getOwnPropertyDescriptor(
   navigator,
   "serviceWorker"
);
const originalSecureContext = Object.getOwnPropertyDescriptor(
   window,
   "isSecureContext"
);
const originalReadyState = Object.getOwnPropertyDescriptor(
   document,
   "readyState"
);

function restoreProperty(
   target: object,
   name: string,
   descriptor: PropertyDescriptor | undefined
) {
   if (descriptor) Object.defineProperty(target, name, descriptor);
   else delete (target as Record<string, unknown>)[name];
}

afterEach(() => {
   vi.restoreAllMocks();
   restoreProperty(navigator, "serviceWorker", originalServiceWorker);
   restoreProperty(window, "isSecureContext", originalSecureContext);
   restoreProperty(document, "readyState", originalReadyState);
});

describe("registerServiceWorker", () => {
   it("registers immediately when document.readyState is already complete", () => {
      const register = vi.fn().mockResolvedValue({});
      Object.defineProperty(navigator, "serviceWorker", {
         value: { register },
         configurable: true,
      });
      Object.defineProperty(window, "isSecureContext", {
         value: true,
         configurable: true,
      });
      Object.defineProperty(document, "readyState", {
         value: "complete",
         configurable: true,
      });

      registerServiceWorker("/euchre/");

      expect(register).toHaveBeenCalledExactlyOnceWith("/euchre/sw.js", {
         scope: "/euchre/",
      });
   });

   it("waits for the window load event when document is not yet complete", () => {
      const register = vi.fn().mockResolvedValue({});
      Object.defineProperty(navigator, "serviceWorker", {
         value: { register },
         configurable: true,
      });
      Object.defineProperty(window, "isSecureContext", {
         value: true,
         configurable: true,
      });
      Object.defineProperty(document, "readyState", {
         value: "interactive",
         configurable: true,
      });

      registerServiceWorker("/euchre/");
      expect(register).not.toHaveBeenCalled();

      window.dispatchEvent(new Event("load"));
      expect(register).toHaveBeenCalledExactlyOnceWith("/euchre/sw.js", {
         scope: "/euchre/",
      });
   });

   it("skips registration in insecure contexts", () => {
      const register = vi.fn().mockResolvedValue({});
      Object.defineProperty(navigator, "serviceWorker", {
         value: { register },
         configurable: true,
      });
      Object.defineProperty(window, "isSecureContext", {
         value: false,
         configurable: true,
      });
      Object.defineProperty(document, "readyState", {
         value: "complete",
         configurable: true,
      });

      registerServiceWorker("/euchre/");
      expect(register).not.toHaveBeenCalled();
   });
});
