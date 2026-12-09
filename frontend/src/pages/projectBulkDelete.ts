/** Pure selection + bulk-delete helpers for the project list (HomePage). */

export function selectAllProjectIds(visibleIds: string[]): string[] {
  return [...visibleIds]
}

export function toggleSelectedProject(selected: string[], id: string): string[] {
  return selected.includes(id) ? selected.filter((item) => item !== id) : [...selected, id]
}

/** Deletes one project at a time via the single-delete path; a failure never stops the rest. */
export async function deleteSelectedProjects(
  ids: string[],
  remove: (id: string) => Promise<void>,
): Promise<{ deleted: string[]; failed: string[] }> {
  const deleted: string[] = []
  const failed: string[] = []
  for (const id of ids) {
    try {
      await remove(id)
      deleted.push(id)
    } catch {
      failed.push(id)
    }
  }
  return { deleted, failed }
}
