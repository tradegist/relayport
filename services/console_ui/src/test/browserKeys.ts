import { flushSync } from "react-dom";
import { vi } from "vitest";

/**
 * Let React render between two listeners of the same key press, as a browser
 * does and jsdom does not. Without it, a dialog that opens on Escape and is
 * closed by that same press looks fine in a test. Call before the page is
 * rendered, and restore the mocks after the test.
 */
export function renderBetweenKeyListeners() {
  const add = window.addEventListener.bind(window);
  const remove = window.removeEventListener.bind(window);
  const wrapped = new Map<EventListenerOrEventListenerObject, EventListener>();
  vi.spyOn(window, "addEventListener").mockImplementation(
    (type: string, listener: EventListenerOrEventListenerObject, options) => {
      if (type !== "keydown" || typeof listener !== "function") {
        add(type, listener, options);
        return;
      }
      const wrapper = (event: Event) => {
        listener(event);
        flushSync(() => undefined);
      };
      wrapped.set(listener, wrapper);
      add(type, wrapper, options);
    },
  );
  vi.spyOn(window, "removeEventListener").mockImplementation(
    (type: string, listener: EventListenerOrEventListenerObject, options) => {
      remove(type, (type === "keydown" && wrapped.get(listener)) || listener, options);
    },
  );
}
