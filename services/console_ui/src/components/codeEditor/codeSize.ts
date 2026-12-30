/** As `MAX_CODE_BYTES` in services/relay_core/user_code_sandbox/limits.py. */
export const MAX_CODE_BYTES = 10 * 1024;

/** The size the server counts: "é" is two bytes. */
export function countBytes(code: string): number {
  return new TextEncoder().encode(code).length;
}
