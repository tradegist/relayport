/** Text of a broker or of a user's code, as the form shows it. Always as text, never as HTML. */

/** With the characters that are invisible or change the direction written out: `\u202e`. */
export function showControlCharacters(text: string): string {
  return text.replace(
    /[\p{Cc}\p{Cf}\u2028\u2029]/gu,
    (character) => `\\u${character.charCodeAt(0).toString(16).padStart(4, "0")}`,
  );
}

export function shortenText(text: string, maxCharacters: number): string {
  return text.length <= maxCharacters ? text : `${text.slice(0, maxCharacters)}…`;
}

/** One value of a trade: text in quotes, so that "10" is not taken for 10. */
export function describeValue(value: unknown): string {
  if (value === null || value === undefined) return "empty";
  return shortenText(showControlCharacters(JSON.stringify(value)), 120);
}
