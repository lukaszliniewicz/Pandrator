import { projectLinkUrl } from './project-link-context';

export type ServerState = 'ready' | 'starting' | 'away';

/** Whether Pandrator answers, asked without anything that could start work. */
export async function askServer(): Promise<ServerState> {
  try {
    const response = await fetch(projectLinkUrl('/api/v1/health'), {
      cache: 'no-store',
      signal: AbortSignal.timeout(5_000)
    });
    if (!response.ok) return 'away';
    const health = (await response.json()) as { ready?: boolean };
    return health.ready === false ? 'starting' : 'ready';
  } catch {
    return 'away';
  }
}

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
  private running = 0;
  private missed = 0;
  private attempts = 0;

  constructor(private readonly options: Options) {}

  start() {
    if (this.running) return;
    this.running = Date.now();
    this.missed = 0;
    this.attempts = 0;
    void this.look(this.running);
  }

  stop() {
    this.running = 0;
    clearTimeout(this.timer);
  }

  private async look(run: number) {
    const state = await this.options.ask();
    if (this.running !== run) return;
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
      if (this.running !== run) return;
    }
    this.timer = setTimeout(() => void this.look(run), delay);
  }
}
