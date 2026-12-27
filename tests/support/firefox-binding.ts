// The conformance application's binding with its page opened in Firefox, a
// browser without the DevTools protocol: the arm then records the page from
// Playwright's own video (src/recorder.ts). Everything else is the notes
// binding's. A real page in a real browser; not a stand-in.
import { firefox } from "playwright-core";
import type { Binding } from "../../src/arm.ts";
import notes from "../../conformance/notes-binding.ts";

const binding: Binding = {
  ...notes,
  name: "notes in Firefox",
  async stage(ctx, use, args) {
    ctx.browser ??= await firefox.launch();
    return notes.stage(ctx, use, args);
  },
};

export default binding;
