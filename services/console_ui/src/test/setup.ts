import "@testing-library/jest-dom/vitest";

import { cleanup, configure } from "@testing-library/react";
import { afterEach } from "vitest";

// How long `findBy…` and `waitFor` wait at most. Their second is not enough for
// the pages with the code editor on a busy machine.
configure({ asyncUtilTimeout: 4000 });

// Testing Library only cleans up by itself when the test globals are on.
afterEach(() => {
  cleanup();
});

// jsdom lacks the browser APIs Mantine relies on.
// https://mantine.dev/guides/vitest/
const getComputedStyle = window.getComputedStyle.bind(window);
window.getComputedStyle = (element) => getComputedStyle(element);
window.HTMLElement.prototype.scrollIntoView = () => undefined;
// The code editor measures its text. It copes with text that has no size.
window.Range.prototype.getClientRects = () => [] as unknown as DOMRectList;

Object.defineProperty(window, "matchMedia", {
  writable: true,
  value: (query: string) => ({
    matches: false,
    media: query,
    onchange: null,
    addListener: () => undefined,
    removeListener: () => undefined,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
    dispatchEvent: () => false,
  }),
});

class ResizeObserverStub {
  observe(): void {
    // Sizes are never reported: components render at their unmeasured default.
  }
  unobserve(): void {
    // Nothing was observed.
  }
  disconnect(): void {
    // Nothing was observed.
  }
}
window.ResizeObserver = ResizeObserverStub;
