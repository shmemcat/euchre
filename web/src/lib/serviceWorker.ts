export function registerServiceWorker(
   baseUrl: string = import.meta.env.BASE_URL
) {
   if (
      typeof navigator === "undefined" ||
      typeof window === "undefined" ||
      !("serviceWorker" in navigator) ||
      !window.isSecureContext
   ) {
      return;
   }
   const register = () => {
      void navigator.serviceWorker
         .register(`${baseUrl}sw.js`, {
            scope: baseUrl,
         })
         .catch(() => {});
   };
   if (document.readyState === "complete") {
      register();
   } else {
      window.addEventListener("load", register, { once: true });
   }
}
