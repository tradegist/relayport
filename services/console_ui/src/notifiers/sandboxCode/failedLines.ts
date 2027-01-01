import type { NotifierCodeError, SandboxCodePreviewResponse } from "../../api/types";

/** Which lines of the code in the form made it fail. Nothing is said of a line that changed since. */

/**
 * Where the line that made the code fail is in `code`, counted from 1.
 *
 * Null once any line that the error names was changed or removed: the user
 * probably repaired it. A line that moved is found by its text, unless several
 * lines have that text.
 */
export function findLineOfLastError(error: NotifierCodeError, code: string): number | null {
  const lines = code.split(/\r\n?|\n/);
  const places = new Map<number, number>();
  for (const { line, text } of error.codeLines) {
    let place = line;
    if (lines[line - 1] !== text) {
      place = lines.indexOf(text) + 1;
      if (place === 0 || lines.lastIndexOf(text) + 1 !== place) return null;
    }
    places.set(line, place);
  }
  // Two lines with the same text, of which one is gone.
  if (new Set(places.values()).size !== places.size) return null;
  return error.line === null ? null : (places.get(error.line) ?? null);
}

/** The lines on which the previewed code failed, each once and in order. */
export function listFailedLinesOfPreview(response: SandboxCodePreviewResponse): number[] {
  const errors = [response.error, ...response.results.map((result) => result.error)];
  const lines = errors.flatMap((error) => error?.line ?? []);
  return [...new Set(lines)].sort((a, b) => a - b);
}
