import { MantineProvider } from "@mantine/core";
import { render, screen } from "@testing-library/react";
import { useState } from "react";
import { expect, it } from "vitest";

import { readCode, writeCode } from "../../test/codeBox";
import { CodeField } from "./CodeField";

function FormOfAnotherNotifier() {
  const [code, setCode] = useState("return { symbol: $context.trade.symbol };");
  return (
    <CodeField
      value={code}
      onChange={setCode}
      description="Return the document to insert."
      seenContexts={[]}
    />
  );
}

it("works in a form whose code returns an object", async () => {
  render(
    <MantineProvider env="test">
      <FormOfAnotherNotifier />
    </MantineProvider>,
  );
  expect(await readCode()).toBe("return { symbol: $context.trade.symbol };");
  expect(screen.getByRole("textbox", { name: "Code" })).toHaveAccessibleDescription(
    /Return the document to insert/,
  );
  expect(screen.queryByText(/has no field/)).not.toBeInTheDocument();

  await writeCode("return {\n  symbol: $context.trade.simbol,\n};");
  expect(await screen.findByText(/Line 2: the trade has no field/)).toBeInTheDocument();
});
