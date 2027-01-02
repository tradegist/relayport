/** One run at a time: deliveries first, then the checks of a save, then previews. */

import type { RunKind } from "./protocol.ts";

type Job = () => Promise<void>;

/** Whose turn comes first. */
const KINDS_IN_ORDER: readonly RunKind[] = ["delivery", "check", "preview"];

export class RunQueue {
  readonly #limits: Record<RunKind, number>;
  readonly #waiting: Record<RunKind, Job[]> = { delivery: [], check: [], preview: [] };
  #isRunning = false;

  constructor(limits: Record<RunKind, number>) {
    this.#limits = limits;
  }

  /**
   * Take `job`, to run it when its turn comes. Returns `null` when too many
   * already wait, else a function that takes the job out if it has not started.
   */
  add(kind: RunKind, job: Job): (() => void) | null {
    const waiting = this.#waiting[kind];
    if (this.#isRunning && waiting.length >= this.#limits[kind]) return null;
    waiting.push(job);
    void this.#runNext();
    return () => {
      const position = waiting.indexOf(job);
      if (position !== -1) waiting.splice(position, 1);
    };
  }

  async #runNext(): Promise<void> {
    if (this.#isRunning) return;
    const kind = KINDS_IN_ORDER.find((waitingKind) => this.#waiting[waitingKind].length > 0);
    const job = kind && this.#waiting[kind].shift();
    if (!job) return;
    this.#isRunning = true;
    try {
      await job();
    } catch (error) {
      console.error("A run failed unexpectedly:", error);
    } finally {
      this.#isRunning = false;
      void this.#runNext();
    }
  }
}
