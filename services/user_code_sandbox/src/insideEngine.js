/*
 * Evaluated inside QuickJS, in the same engine as the user's code and before
 * it. This is the only place that touches the values the user's code returns
 * or throws: here, reading them is covered by the engine's time and memory
 * limits. What leaves is one text of limited length.
 *
 * The user's code can replace anything on the built-in objects, so everything
 * used after it has run is taken from them first, and text is only put
 * together with `+`.
 */
(function prepareEngine(limitsJson, tradeJson) {
  "use strict";

  const limits = JSON.parse(limitsJson);
  const { apply, defineProperty, ownKeys } = Reflect;
  const { isArray } = Array;
  const { isFinite } = Number;
  const { stringify } = JSON;
  const { slice, toWellFormed } = String.prototype;
  const toText = String;

  const NO_TIME_ZONES =
    "Time zones are not available here: dates are in UTC. " +
    "Use toISOString(), or the getUTC… methods, and add the hours yourself";
  const NO_INTL =
    "Intl is not available here. Format numbers and dates yourself: toFixed() for numbers, " +
    "toISOString() or the getUTC… methods for dates (dates are in UTC)";
  /* What the engine's ReferenceError says when the code names Intl, which the engine does not have. */
  const INTL_IS_NOT_DEFINED = "'Intl' is not defined";

  /* The engine has no time zone data. Without this, it ignores the option and returns a wrong time. */
  for (const name of ["toLocaleString", "toLocaleDateString", "toLocaleTimeString"]) {
    const original = Date.prototype[name];
    defineProperty(Date.prototype, name, {
      value: function (locales, options) {
        const timeZone = options === undefined || options === null ? undefined : options.timeZone;
        if (timeZone !== undefined && timeZone !== "UTC") throw new Error(NO_TIME_ZONES);
        return apply(original, this, [locales, options]);
      },
      writable: true,
      configurable: true,
    });
  }

  /* Global properties, not parameters: the user's code can declare a variable of the same name. */
  const trade = JSON.parse(tradeJson);
  for (const name of ownKeys(trade)) {
    defineProperty(globalThis, name, {
      value: trade[name],
      writable: true,
      enumerable: true,
      configurable: true,
    });
  }

  function toErrorText(message, stack) {
    return (
      '{"error":' +
      stringify(apply(toWellFormed, apply(slice, message, [0, limits.maxErrorCharacters]), [])) +
      ',"stack":' +
      stringify(apply(toWellFormed, apply(slice, stack, [0, 2000]), [])) +
      "}"
    );
  }

  function describeThrown(thrown) {
    if (thrown === null) {
      /* What the engine throws when it has no memory left for an error. */
      return toErrorText("The code threw null, or ran out of memory", "");
    }
    if (typeof thrown !== "object") {
      return toErrorText("The code threw " + toText(thrown), "");
    }
    const { name, message, stack } = thrown;
    if (typeof message !== "string" || message === "") {
      return toErrorText("The code threw an object without a message", "");
    }
    /* Intl is not defined, so `typeof Intl` answers. Code that uses it is told what to do instead. */
    const reason = name === "ReferenceError" && message === INTL_IS_NOT_DEFINED ? NO_INTL : message;
    return toErrorText(
      typeof name === "string" && name !== "" ? name + ": " + reason : reason,
      typeof stack === "string" ? stack : "",
    );
  }

  function toCellsText(row) {
    if (!isArray(row)) {
      return toErrorText("The code must return an array, for example: return [symbol, volume]", "");
    }
    const cellCount = row.length;
    if (typeof cellCount !== "number" || !(cellCount >= 1)) {
      return toErrorText("The code returned an empty array: a row needs at least one cell", "");
    }
    if (!(cellCount <= limits.maxCells)) {
      return toErrorText(
        "The code returned " + cellCount + " cells: at most " + limits.maxCells + " are allowed",
        "",
      );
    }
    let cells = "";
    let characters = 0;
    for (let index = 0; index < cellCount; index += 1) {
      const cell = row[index];
      const type = typeof cell;
      let text;
      if (cell === null || type === "undefined") {
        text = "null";
      } else if (type === "string") {
        if (cell.length > limits.maxCellCharacters) {
          return toErrorText(
            "Cell " +
              (index + 1) +
              " has " +
              cell.length +
              " characters: at most " +
              limits.maxCellCharacters +
              " are allowed",
            "",
          );
        }
        characters += cell.length;
        text = stringify(apply(toWellFormed, cell, []));
      } else if (type === "boolean") {
        text = cell ? "true" : "false";
      } else if (type === "number" && isFinite(cell)) {
        text = stringify(cell);
      } else {
        return toErrorText(
          "Cell " +
            (index + 1) +
            " is " +
            (type === "number" ? toText(cell) : "a value of type " + type) +
            ": a cell must be text, a number, true or false, or empty",
          "",
        );
      }
      cells += (index === 0 ? "" : ",") + text;
    }
    if (characters > limits.maxRowCharacters) {
      return toErrorText(
        "The row has " +
          characters +
          " characters: at most " +
          limits.maxRowCharacters +
          " are allowed",
        "",
      );
    }
    return '{"cells":[' + cells + "]}";
  }

  /*
   * `evaluated` is what evaluating the user's code gave: the function to call
   * for the row or, with `hasThrown`, what that evaluation threw. Code that
   * closes the function it is put in runs during the evaluation.
   */
  return function buildRow(evaluated, hasThrown) {
    try {
      if (hasThrown) throw evaluated;
      return toCellsText(evaluated());
    } catch (thrown) {
      try {
        return describeThrown(thrown);
      } catch {
        return toErrorText("The code failed, and its error could not be read", "");
      }
    }
  };
});
