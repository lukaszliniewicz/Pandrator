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
    const { items } = await translationProjectApi.operations(projectId);
    const running = items.find((item) =>
      ['running', 'canceling'].includes(item.status)
    );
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
