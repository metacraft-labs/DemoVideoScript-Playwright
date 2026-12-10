// The conformance binding plus a failureSnapshot hook (DemoVideoScript-Format
// §8.3), for the arm's failure-snapshot tests. FAILURE_SNAPSHOT_MODE picks
// what the hook does: "files" (the default) returns a file read from the page
// together with every file the arm must refuse or cut; "throws" throws; "hangs"
// never settles. Each call appends a line to FAILURE_SNAPSHOT_CALLS when it is
// set, so a test can tell whether the hook ran.
import { appendFileSync } from "node:fs";
import notes from "../../conformance/notes-binding.ts";
import type { Binding } from "../../src/arm.ts";

const binding: Binding = {
  ...notes,
  name: "notes-app DOM, with a failure snapshot",
  async failureSnapshot(ctx) {
    const calls = process.env.FAILURE_SNAPSHOT_CALLS;
    if (calls) appendFileSync(calls, "called\n");
    const mode = process.env.FAILURE_SNAPSHOT_MODE ?? "files";
    if (mode === "throws") throw new Error("the hook failed on purpose");
    if (mode === "hangs") return new Promise<Record<string, string>>(() => {});
    const notesShown = await ctx.page!.evaluate(
      () => document.querySelectorAll("[data-role='note'], .note").length,
    );
    return {
      "page.json": JSON.stringify({
        title: await ctx.page!.title(),
        notesShown,
      }),
      "../escape.txt": "outside failure/",
      "surface.png": "not a PNG",
      "big.txt": "x".repeat(2 * 1024 * 1024),
      "after-the-budget.txt": "no room left",
    };
  },
};

export default binding;
