import { SvelteSet } from 'svelte/reactivity';
import { ApiError } from './api';
import { errorMessage } from './errors';

/**
 * What the buttons of one page or dialog do. Each runs once at a time, shows
 * that it runs, and says where it was pressed why it did not work.
 */
export class FormActions {
  error = $state('');
  private readonly running = new SvelteSet<string>();

  /** `reread` loads the settings again after somebody else has changed them. */
  constructor(private readonly reread?: () => Promise<unknown>) {}

  /** Whether this button works; without a name, whether any does. */
  busy(name?: string): boolean {
    return name ? this.running.has(name) : this.running.size > 0;
  }

  /** True when the work was done. */
  async run(name: string, work: () => Promise<unknown>): Promise<boolean> {
    if (this.running.has(name)) return false;
    this.running.add(name);
    this.error = '';
    try {
      await work();
      return true;
    } catch (caught) {
      this.error = await this.reason(caught);
      return false;
    } finally {
      this.running.delete(name);
    }
  }

  private async reason(caught: unknown): Promise<string> {
    if (
      !this.reread ||
      !(caught instanceof ApiError) ||
      caught.code !== 'revision_conflict'
    )
      return errorMessage(caught);
    try {
      await this.reread();
    } catch {
      return errorMessage(caught);
    }
    return 'These settings were changed somewhere else meanwhile and have been read again. Check your entries, then save once more.';
  }
}
