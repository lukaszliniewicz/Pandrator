import type { ServerState } from './api';

type Options = {
  ask: () => Promise<ServerState>;
  /** Told on every answer, but of an absence only when it was seen twice. */
  report: (state: ServerState) => void;
  /** The server answers: open the live updates again. Called until stop(). */
  recover: () => Promise<void>;
};

const AWAY_DELAY_MS = 3_000;
const LONGEST_DELAY_MS = 15_000;

/** Looks after the page from the moment its live updates end until they are back. */
export class ConnectionWatch {
  private timer?: ReturnType<typeof setTimeout>;
  private running = false;
  /** Counted up at every start, so an answer to an earlier one is known. */
  private run = 0;
  private missed = 0;
  private attempts = 0;

  constructor(private readonly options: Options) {}

  start() {
    if (this.running) return;
    this.running = true;
    this.run += 1;
    this.missed = 0;
    this.attempts = 0;
    void this.look(this.run);
  }

  get watching() {
    return this.running;
  }

  stop() {
    this.running = false;
    clearTimeout(this.timer);
  }

  private async look(run: number) {
    const over = () => !this.running || this.run !== run;
    const state = await this.options.ask();
    if (over()) return;
    if (state === 'away') {
      this.missed += 1;
      if (this.missed > 1) this.options.report(state);
    } else {
      this.missed = 0;
      this.options.report(state);
    }
    let delay = AWAY_DELAY_MS;
    if (state === 'ready') {
      this.attempts += 1;
      delay = Math.min(LONGEST_DELAY_MS, this.attempts * 5_000);
      await this.options.recover().catch(() => undefined);
      if (over()) return;
    }
    this.timer = setTimeout(() => void this.look(run), delay);
  }
}
