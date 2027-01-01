import { EditorView } from "@codemirror/view";
import { act, screen } from "@testing-library/react";

/** The code editor on the page, once it is loaded. */
export async function findCodeEditor(): Promise<EditorView> {
  const view = EditorView.findFromDOM(await screen.findByRole("textbox", { name: "Code" }));
  if (view === null) throw new Error("The code box is not the editor");
  return view;
}

/** Replace the code, as typing over it does. jsdom has no layout, so no keys are typed. */
export async function writeCode(code: string): Promise<void> {
  const view = await findCodeEditor();
  act(() => {
    view.dispatch({
      changes: { from: 0, to: view.state.doc.length, insert: code },
      selection: { anchor: code.length },
    });
  });
}

export async function readCode(): Promise<string> {
  return (await findCodeEditor()).state.doc.toString();
}

/** The text of each line that is marked as failed, in order. */
export async function readMarkedLines(): Promise<(string | null)[]> {
  const { dom } = await findCodeEditor();
  return [...dom.querySelectorAll(".cm-failedLine")].map((line) => line.textContent);
}
