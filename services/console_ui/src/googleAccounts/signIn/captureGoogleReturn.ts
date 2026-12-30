import { takeGoogleReturn } from "./googleReturn";

/**
 * What Google returned to this page. Null on any other page.
 *
 * `main.tsx` imports this module before every other one, so the code has left
 * the address before React, the router or any other code runs.
 */
export const capturedGoogleReturn = takeGoogleReturn(window.location, window.history);
