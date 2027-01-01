import type { ApiSchema } from './api';
import type { ProjectOperation } from './api-models';
import { translationProjectApi } from './domain-api';
import { errorMessage } from './errors';

export type FoundOperations = {
  items: ApiSchema<'ProjectOperationLine'>[];
  /** The newest that is still at work, in full. */
  running: ProjectOperation | null;
  error: string;
};

export const NO_OPERATIONS: FoundOperations = {
  items: [],
  running: null,
  error: ''
};

/** What this person began in the project, also in another tab or browser. */
export async function findOperations(
  projectId: string
): Promise<FoundOperations> {
  try {
    const atWork = (item: { status: string }) =>
      ['running', 'canceling'].includes(item.status);
    const { items } = await translationProjectApi.operations(projectId);
    let running = items.find(atWork);
    // A full answer may leave out an older one that still works: 100 is the
    // most the program gives.
    if (!running && items.length === 20)
      running = (
        await translationProjectApi.operations(projectId, 100)
      ).items.find(atWork);
    return {
      items,
      running: running
        ? await translationProjectApi.operation(running.id)
        : null,
      error: ''
    };
  } catch (caught) {
    return { ...NO_OPERATIONS, error: errorMessage(caught) };
  }
}
