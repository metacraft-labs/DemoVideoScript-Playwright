// The arm through the real runner, against the conformance application's web
// build in a real browser: recordings, target picking (hit), refusals, and the
// generated protocol types. No stand-ins.
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import {
  existsSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  rmSync,
  statSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const root = new URL("..", import.meta.url).pathname;
const dvs = process.env.DVS_BIN!;
const dvsRoot = process.env.DVS_ROOT!;
const pack = join(dvsRoot, "conformance/pack/notes-app.pack.yaml");
const scenarios = join(dvsRoot, "conformance/scenarios");
const arm = `cmd:node ${join(root, "src/main.ts")} --binding ${join(root, "conformance/notes-binding.ts")}`;

function run(args: string[]) {
  return spawnSync(dvs, args, { encoding: "utf8", timeout: 600_000 });
}

/** One ffprobe entry of a video's first video stream or its container, as CSV. */
function probe(video: string, entries: string): string {
  const ffprobe = (process.env.FFMPEG_BIN ?? "ffmpeg").replace(
    /ffmpeg$/,
    "ffprobe",
  );
  const r = spawnSync(
    ffprobe,
    [
      "-v",
      "error",
      "-select_streams",
      "v:0",
      "-show_entries",
      entries,
      "-of",
      "csv=p=0",
      video,
    ],
    { encoding: "utf8" },
  );
  assert.equal(r.status, 0, r.stderr);
  return r.stdout.trim();
}

test(
  "a realistic run records a playable video and a still per step",
  { timeout: 600_000 },
  () => {
    const dir = mkdtempSync(join(tmpdir(), "dvs-pw-rec-"));
    try {
      const r = run([
        "run",
        join(scenarios, "drag-to-reorder.yaml"),
        "--pack",
        pack,
        "--backend",
        arm,
        "--mode",
        "realistic",
        "--record",
        "always",
        "--out",
        dir,
      ]);
      assert.equal(r.status, 0, r.stdout + r.stderr);
      const video = join(dir, "session.mkv");
      assert.ok(statSync(video).size > 10_000, "the video has frames");
      // a Matroska file starts with the EBML magic
      assert.deepEqual(
        [...readFileSync(video).subarray(0, 4)],
        [0x1a, 0x45, 0xdf, 0xa3],
      );
      // lossless RGB: the page's frames as they were, for the one final encode
      assert.equal(probe(video, "stream=codec_name,pix_fmt"), "h264,gbrp");
      const m = JSON.parse(readFileSync(join(dir, "manifest.json"), "utf8"));
      assert.equal(m.outcome, "passed");
      assert.deepEqual(m.media, [video]);
      // where the recording begins in the video, so a step's offset in it is known
      const v = JSON.parse(
        readFileSync(join(dir, "session.video.json"), "utf8"),
      );
      assert.ok(
        v.videoStartedAt > 0 && v.recordingStartedAt > 0,
        JSON.stringify(v),
      );
      assert.equal(v.leadMs, v.recordingStartedAt - v.videoStartedAt);
      assert.equal(v.capture, "cdp-screencast");
      // the video covers the whole run: every step ends inside it, and it does
      // not run on far past the last one (it was a third to two thirds of the
      // run when Playwright's own video was used, on a loaded host)
      const duration = Number(probe(video, "format=duration")) * 1000;
      const lastEnd = Math.max(...m.steps.map((s: any) => s.endMs));
      const lastInVideo = v.leadMs + (lastEnd - m.recordingStartMs);
      assert.ok(
        duration >= lastInVideo - 100,
        `video ${duration} ms, last step ends at ${lastInVideo} ms`,
      );
      assert.ok(
        duration <= lastInVideo + 10_000,
        `video ${duration} ms, last step ends at ${lastInVideo} ms`,
      );
      for (const s of m.steps) {
        const png = join(dir, "steps", `${s.index}-${s.kind}.png`);
        assert.ok(existsSync(png), png);
        assert.deepEqual(
          [...readFileSync(png).subarray(1, 4)],
          [0x50, 0x4e, 0x47],
        ); // "PNG"
      }
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  },
);

// A browser without the DevTools protocol (Firefox): the arm opens its page
// with Playwright's recordVideo and records it from that, says so in the
// recording's timing file (the runner keeps a backend's stderr to itself, so
// that file is the record a reader has), and the video is a playable Matroska
// like the screencast's. A Chromium-only recorder failed every Firefox run before its
// first step.
const firefoxArm = `cmd:node ${join(root, "src/main.ts")} --binding ${join(root, "tests/support/firefox-binding.ts")}`;
test(
  "a Firefox run is recorded from Playwright's video, and its timing file says so",
  { timeout: 600_000 },
  () => {
    const dir = mkdtempSync(join(tmpdir(), "dvs-pw-rec-ff-"));
    try {
      const r = run([
        "run",
        join(scenarios, "drag-to-reorder.yaml"),
        "--pack",
        pack,
        "--backend",
        firefoxArm,
        "--mode",
        "fast",
        "--record",
        "always",
        "--out",
        dir,
      ]);
      assert.equal(r.status, 0, r.stdout + r.stderr);
      const video = join(dir, "session.mkv");
      assert.deepEqual(
        [...readFileSync(video).subarray(0, 4)],
        [0x1a, 0x45, 0xdf, 0xa3],
      );
      assert.equal(probe(video, "stream=codec_name"), "vp8");
      assert.ok(
        Number(probe(video, "format=duration")) > 0.5,
        "the video has a length",
      );
      const v = JSON.parse(
        readFileSync(join(dir, "session.video.json"), "utf8"),
      );
      assert.equal(v.capture, "playwright-recordVideo");
      assert.ok(
        v.videoStartedAt > 0 && v.recordingStartedAt >= v.videoStartedAt,
        JSON.stringify(v),
      );
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  },
);

test(
  "two clients: steps reach the client they name, and each client is recorded",
  { timeout: 600_000 },
  () => {
    const dir = mkdtempSync(join(tmpdir(), "dvs-pw-clients-"));
    try {
      const r = run([
        "run",
        join(root, "tests/scenarios/two-clients.yaml"),
        "--pack",
        pack,
        "--backend",
        arm,
        "--record",
        "always",
        "--out",
        dir,
      ]);
      assert.equal(r.status, 0, r.stdout + r.stderr);
      const m = JSON.parse(readFileSync(join(dir, "manifest.json"), "utf8"));
      assert.equal(m.outcome, "passed");
      assert.ok(m.backend.capabilities.includes("client.multi"));
      // a, b and the duplicated tab c each have a video
      for (const c of ["a", "b", "c"]) {
        const video = join(dir, `session.${c}.mkv`);
        assert.ok(statSync(video).size > 1_000, video);
        assert.deepEqual(
          [...readFileSync(video).subarray(0, 4)],
          [0x1a, 0x45, 0xdf, 0xa3],
        );
        const v = JSON.parse(
          readFileSync(join(dir, `session.${c}.video.json`), "utf8"),
        );
        assert.equal(v.client, c);
        assert.equal(v.leadMs, v.recordingStartedAt - v.videoStartedAt);
      }
      assert.deepEqual(
        m.steps.slice(0, 2).map((s: any) => s.client),
        ["b", "a"],
      );
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  },
);

test(
  "a failing run leaves its recording under the build directory",
  { timeout: 600_000 },
  () => {
    const build = mkdtempSync(join(tmpdir(), "dvs-pw-fail-"));
    try {
      const r = spawnSync(
        dvs,
        [
          "run",
          join(root, "tests/scenarios/broken-expectation.yaml"),
          "--pack",
          pack,
          "--backend",
          arm,
        ],
        {
          encoding: "utf8",
          timeout: 600_000,
          env: { ...process.env, BUILD_DIR: build },
        },
      );
      assert.equal(r.status, 1, r.stdout + r.stderr);
      const group = join(
        build,
        "scenario-runs",
        "playwright-broken-expectation",
        "playwright",
      );
      const runs = readdirSync(group);
      assert.equal(runs.length, 1);
      const dir = join(group, runs[0]);
      assert.ok(r.stdout.includes(`recording: ${dir}`), r.stdout);
      const m = JSON.parse(readFileSync(join(dir, "manifest.json"), "utf8"));
      assert.equal(m.outcome, "failed");
      assert.equal(m.runId, runs[0]);
      for (const f of [
        "steps/1-state.json",
        "steps/1-key.png",
        "steps/2-state.json",
        "failure/observation.json",
        "failure/surface.png",
        "failure/backend.log",
        "session.mkv",
      ]) {
        assert.ok(existsSync(join(dir, f)), f);
      }
    } finally {
      rmSync(build, { recursive: true, force: true });
    }
  },
);

// §8.3: the runner's failure still also writes what the binding's
// failureSnapshot hook returns, beside the screenshot, within the arm's rules:
// one plain name, never a runner file, at most 1 MiB in all. The hook runs on
// the failure path only, and a hook that throws or hangs costs nothing but its
// own files.
const snapshotArm = `cmd:node ${join(root, "src/main.ts")} --binding ${join(root, "tests/support/failure-snapshot-binding.ts")}`;

function failingRunWithSnapshot(mode: string) {
  const build = mkdtempSync(join(tmpdir(), "dvs-pw-snap-"));
  const calls = join(build, "calls.txt");
  const r = spawnSync(
    dvs,
    [
      "run",
      join(root, "tests/scenarios/broken-expectation.yaml"),
      "--pack",
      pack,
      "--backend",
      snapshotArm,
    ],
    {
      encoding: "utf8",
      timeout: 600_000,
      env: {
        ...process.env,
        BUILD_DIR: build,
        FAILURE_SNAPSHOT_MODE: mode,
        FAILURE_SNAPSHOT_CALLS: calls,
      },
    },
  );
  const group = join(
    build,
    "scenario-runs",
    "playwright-broken-expectation",
    "playwright",
  );
  const dir = join(group, readdirSync(group)[0]);
  return { build, calls, r, dir, failure: join(dir, "failure") };
}

test(
  "a failure's recording holds the binding's failureSnapshot files, within the arm's rules",
  { timeout: 600_000 },
  () => {
    const { build, calls, r, dir, failure } = failingRunWithSnapshot("files");
    try {
      assert.equal(r.status, 1, r.stdout + r.stderr);
      assert.equal(readFileSync(calls, "utf8"), "called\n");
      const page = JSON.parse(readFileSync(join(failure, "page.json"), "utf8"));
      assert.equal(typeof page.title, "string");
      assert.ok(page.notesShown >= 0);
      // a name that is not one plain segment is dropped, wherever it points
      assert.ok(!existsSync(join(dir, "escape.txt")));
      assert.ok(!readdirSync(failure).some((f) => f.includes("escape")));
      // the runner's screenshot is never replaced
      assert.deepEqual(
        [...readFileSync(join(failure, "surface.png")).subarray(0, 4)],
        [0x89, 0x50, 0x4e, 0x47],
      );
      // one call writes at most 1 MiB in all, and a cut file says so
      const big = readFileSync(join(failure, "big.txt"), "utf8");
      assert.ok(statSync(join(failure, "big.txt")).size <= 1024 * 1024);
      assert.match(
        big,
        /\[truncated by the arm: 2097152 bytes, 1048576 bytes per failure\]\n$/,
      );
      assert.ok(!existsSync(join(failure, "after-the-budget.txt")));
      // and the failure is still the step's own
      const m = JSON.parse(readFileSync(join(dir, "manifest.json"), "utf8"));
      assert.equal(m.outcome, "failed");
      assert.match(m.message, /step 2 \(expect\) failed/);
    } finally {
      rmSync(build, { recursive: true, force: true });
    }
  },
);

test(
  "a failureSnapshot hook that throws or hangs costs only its own files",
  { timeout: 900_000 },
  () => {
    for (const mode of ["throws", "hangs"]) {
      const { build, calls, r, dir, failure } = failingRunWithSnapshot(mode);
      try {
        assert.equal(r.status, 1, mode + ": " + r.stdout + r.stderr);
        assert.equal(readFileSync(calls, "utf8"), "called\n", mode);
        for (const f of ["observation.json", "surface.png", "backend.log"]) {
          assert.ok(existsSync(join(failure, f)), `${mode}: ${f}`);
        }
        assert.deepEqual(
          readdirSync(failure).sort(),
          ["backend.log", "observation.json", "surface.png"],
          mode,
        );
        const m = JSON.parse(readFileSync(join(dir, "manifest.json"), "utf8"));
        assert.equal(m.outcome, "failed", mode);
        assert.match(m.message, /step 2 \(expect\) failed/, mode);
      } finally {
        rmSync(build, { recursive: true, force: true });
      }
    }
  },
);

test(
  "a passing run never calls the failureSnapshot hook",
  { timeout: 600_000 },
  () => {
    const dir = mkdtempSync(join(tmpdir(), "dvs-pw-snap-pass-"));
    const calls = join(dir, "calls.txt");
    try {
      const r = spawnSync(
        dvs,
        [
          "run",
          join(scenarios, "drag-to-reorder.yaml"),
          "--pack",
          pack,
          "--backend",
          snapshotArm,
          "--record",
          "always",
          "--out",
          join(dir, "rec"),
        ],
        {
          encoding: "utf8",
          timeout: 600_000,
          env: { ...process.env, FAILURE_SNAPSHOT_CALLS: calls },
        },
      );
      assert.equal(r.status, 0, r.stdout + r.stderr);
      assert.ok(!existsSync(calls), "the hook ran on a passing run");
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  },
);

test(
  "hit names the page object under a point by its semantic locator",
  { timeout: 180_000 },
  async () => {
    const { spawn } = await import("node:child_process");
    const { createInterface } = await import("node:readline");
    const p = spawn(
      "node",
      [
        join(root, "src/main.ts"),
        "--binding",
        join(root, "conformance/notes-binding.ts"),
      ],
      { stdio: ["pipe", "pipe", "inherit"] },
    );
    const lines = createInterface({ input: p.stdout! })[Symbol.asyncIterator]();
    let id = 0;
    async function call(req: Record<string, unknown>): Promise<any> {
      p.stdin!.write(JSON.stringify({ ...req, id: ++id }) + "\n");
      const next = await Promise.race([
        lines.next(),
        new Promise<never>((_, reject) =>
          setTimeout(
            () => reject(new Error(`no answer to ${req.call} within 60 s`)),
            60_000,
          ).unref(),
        ),
      ]);
      const res = JSON.parse(String(next.value));
      assert.equal(res.id, id);
      assert.equal(res.ok, true, JSON.stringify(res));
      return res;
    }
    try {
      await call({ call: "hello", protocol: 1 });
      await call({
        call: "stage",
        use: "seed-notes",
        with: {
          fixture: join(dvsRoot, "conformance/fixtures/three-notes.json"),
          $base: ".",
        },
      });
      await call({ call: "stage", use: "launch-app", with: { $base: "." } });
      await call({ call: "end-stage" });
      const loc = await call({
        call: "locate",
        locator: {
          segments: [
            { role: "note-list" },
            { role: "note", keys: { title: "Groceries" } },
          ],
        },
      });
      const g = (
        await call({
          call: "read",
          instance: loc.instance,
          properties: ["geometry"],
        })
      ).values.geometry;
      const h = await call({ call: "hit", x: g.x + g.w / 2, y: g.y + g.h / 2 });
      assert.equal(h.locator, 'note-list/note[title="Groceries"]');
      const amb = await call({
        call: "locate",
        locator: { segments: [{ role: "note-list" }, { role: "note" }] },
      });
      assert.equal(amb.outcome, "ambiguous");
      assert.deepEqual(amb.candidates.sort(), [
        'note[title="Groceries"]',
        'note[title="Recipes"]',
        'note[title="Taxes"]',
      ]);
      const none = await call({
        call: "locate",
        locator: {
          segments: [
            { role: "note-list" },
            { role: "note", keys: { title: "Nothing" } },
          ],
        },
      });
      assert.equal(none.outcome, "none");
      const outside = await call({ call: "hit", x: -5, y: -5 });
      assert.equal(outside.locator, null);
      await call({ call: "shutdown" });
    } finally {
      p.kill();
      p.stdout!.destroy();
    }
  },
);

test(
  "children answers every child of a role, with its properties, from one read",
  { timeout: 180_000 },
  async () => {
    const { spawn } = await import("node:child_process");
    const { createInterface } = await import("node:readline");
    const p = spawn(
      "node",
      [
        join(root, "src/main.ts"),
        "--binding",
        join(root, "conformance/notes-binding.ts"),
      ],
      { stdio: ["pipe", "pipe", "inherit"] },
    );
    const lines = createInterface({ input: p.stdout! })[Symbol.asyncIterator]();
    let id = 0;
    async function call(req: Record<string, unknown>): Promise<any> {
      p.stdin!.write(JSON.stringify({ ...req, id: ++id }) + "\n");
      const next = await Promise.race([
        lines.next(),
        new Promise<never>((_, reject) =>
          setTimeout(
            () => reject(new Error(`no answer to ${req.call} within 60 s`)),
            60_000,
          ).unref(),
        ),
      ]);
      const res = JSON.parse(String(next.value));
      assert.equal(res.id, id);
      assert.equal(res.ok, true, JSON.stringify(res));
      return res;
    }
    try {
      const hello = await call({ call: "hello", protocol: 1 });
      // The runner takes the batched route only when this is declared.
      assert.ok(hello.capabilities.includes("observe.children"));
      await call({
        call: "stage",
        use: "seed-notes",
        with: {
          fixture: join(dvsRoot, "conformance/fixtures/three-notes.json"),
          $base: ".",
        },
      });
      await call({ call: "stage", use: "launch-app", with: { $base: "." } });
      await call({ call: "end-stage" });
      const list = await call({
        call: "locate",
        locator: { segments: [{ role: "note-list" }] },
      });
      const all = await call({
        call: "children",
        instance: list.instance,
        role: "note",
        properties: ["title"],
      });
      assert.deepEqual(all.children.map((c: any) => c.values.title).sort(), [
        "Groceries",
        "Recipes",
        "Taxes",
      ]);
      assert.equal(all.truncated, false);
      // Each child's instance reads like a located one.
      const g = await call({
        call: "read",
        instance: all.children[1].instance,
        properties: ["title"],
      });
      assert.equal(g.values.title, all.children[1].values.title);
      const two = await call({
        call: "children",
        instance: list.instance,
        role: "note",
        properties: ["title"],
        limit: 2,
      });
      assert.equal(two.children.length, 2);
      assert.equal(two.truncated, true);
      const none = await call({
        call: "children",
        instance: list.instance,
        role: "no-such-role",
        properties: [],
      });
      assert.deepEqual(none.children, []);
      // by locator (observe.children.by-locator): the list resolved and its
      // notes read in the same answer
      assert.ok(hello.capabilities.includes("observe.children.by-locator"));
      const at = await call({
        call: "children",
        locator: { segments: [{ role: "note-list" }] },
        role: "note",
        properties: ["title"],
      });
      assert.equal(at.outcome, "one");
      assert.equal(at.role, "note-list");
      assert.deepEqual(at.children.map((c: any) => c.values.title).sort(), [
        "Groceries",
        "Recipes",
        "Taxes",
      ]);
      const missing = await call({
        call: "children",
        locator: { segments: [{ role: "no-such-list" }] },
        role: "note",
        properties: [],
      });
      assert.equal(missing.outcome, "none");
      assert.deepEqual(missing.children, []);
      await call({ call: "shutdown" });
    } finally {
      p.kill();
      p.stdout!.destroy();
    }
  },
);

test(
  "settled waits for the last of several redraw bursts",
  { timeout: 300_000 },
  () => {
    const slowArm = `cmd:node ${join(root, "src/main.ts")} --binding ${join(root, "tests/support/slow-binding.ts")}`;
    for (let i = 0; i < 3; i++) {
      const r = run([
        "run",
        join(root, "tests/scenarios/slow-redraw.yaml"),
        "--pack",
        join(root, "tests/support/slow.pack.yaml"),
        "--backend",
        slowArm,
        "--record",
        "off",
      ]);
      assert.equal(r.status, 0, r.stdout + r.stderr);
    }
  },
);

test(
  "the stage's page may take longer than 30 s to load",
  { timeout: 300_000 },
  () => {
    // The page's load event comes 35 s after the navigation (the slow binding's
    // `launch-slow-load` holds back an image): past Playwright's 30 s default,
    // which a loaded host reaches with a real application. The run waits for
    // it, as for a client's open, and passes.
    const slowArm = `cmd:node ${join(root, "src/main.ts")} --binding ${join(root, "tests/support/slow-binding.ts")}`;
    const started = Date.now();
    const r = run([
      "run",
      join(root, "tests/scenarios/slow-load.yaml"),
      "--pack",
      join(root, "tests/support/slow.pack.yaml"),
      "--backend",
      slowArm,
      "--record",
      "off",
    ]);
    assert.equal(r.status, 0, r.stdout + r.stderr);
    assert.ok(Date.now() - started >= 35_000, "the load event was held back");
  },
);

test(
  "the protocol types are the schema's: a changed schema makes them stale",
  { timeout: 60_000 },
  () => {
    const schema = JSON.parse(
      readFileSync(
        join(dvsRoot, "schemas/v1/backend-protocol.schema.json"),
        "utf8",
      ),
    );
    execFileSync(
      "node",
      [
        join(root, "scripts/gen-protocol-types.ts"),
        join(dvsRoot, "schemas/v1/backend-protocol.schema.json"),
        "--check",
      ],
      { cwd: root },
    );
    schema.$defs["response-await"].properties.extra = { type: "string" };
    const dir = mkdtempSync(join(tmpdir(), "dvs-pw-schema-"));
    try {
      const changed = join(dir, "s.json");
      writeFileSync(changed, JSON.stringify(schema));
      const r = spawnSync(
        "node",
        [join(root, "scripts/gen-protocol-types.ts"), changed, "--check"],
        { cwd: root, encoding: "utf8" },
      );
      assert.notEqual(r.status, 0);
      assert.match(r.stderr, /stale/);
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  },
);

// An Electron application's window, launched by the binding with Playwright's
// Electron driver (the arm did not open it), is recorded by the arm like a page
// it opened: lossless, at the window's own size, for the whole run. Electron
// needs a display: the run goes under xvfb-run when there is none.
test(
  "an Electron window the binding launched is recorded for the whole run",
  { timeout: 600_000 },
  () => {
    const dir = mkdtempSync(join(tmpdir(), "dvs-pw-electron-"));
    try {
      const electronArm = `cmd:node ${join(root, "src/main.ts")} --binding ${join(root, "tests/support/electron-binding.ts")}`;
      const args = [
        "run",
        join(root, "tests/scenarios/slow-redraw.yaml"),
        "--pack",
        join(root, "tests/support/slow.pack.yaml"),
        "--backend",
        electronArm,
        "--record",
        "always",
        "--out",
        dir,
      ];
      const r = process.env.DISPLAY
        ? spawnSync(dvs, args, { encoding: "utf8", timeout: 600_000 })
        : spawnSync(
            "xvfb-run",
            ["-a", "-s", "-screen 0 1280x800x24", dvs, ...args],
            { encoding: "utf8", timeout: 600_000 },
          );
      assert.equal(r.status, 0, r.stdout + r.stderr);
      const video = join(dir, "session.mkv");
      const m = JSON.parse(readFileSync(join(dir, "manifest.json"), "utf8"));
      assert.deepEqual(m.media, [video]);
      const [codec, w, h, pix] = probe(
        video,
        "stream=codec_name,width,height,pix_fmt",
      ).split(",");
      assert.equal(`${codec},${pix}`, "h264,gbrp");
      // the window's size: a screenshot of the page at the end of the run is the same size
      const still = join(
        dir,
        "steps",
        `${m.steps.at(-1).index}-${m.steps.at(-1).kind}.png`,
      );
      const [sw, sh] = probe(still, "stream=width,height").split(",");
      assert.deepEqual([w, h], [sw, sh]);
      const v = JSON.parse(
        readFileSync(join(dir, "session.video.json"), "utf8"),
      );
      const duration = Number(probe(video, "format=duration")) * 1000;
      const lastInVideo =
        v.leadMs +
        (Math.max(...m.steps.map((s: any) => s.endMs)) - m.recordingStartMs);
      assert.ok(
        duration >= lastInVideo - 100 && duration <= lastInVideo + 10_000,
        `video ${duration} ms, last step ends at ${lastInVideo} ms`,
      );
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  },
);

// A page that keeps redrawing for 7 s after a key, longer than the settle
// timeout after an input: the arm reports it still changing (progress), so
// the runner waits on and the step passes. Without the report the settle
// fails at its timeout ("did not settle").
test(
  "a page still redrawing past the settle timeout is waited for, not failed",
  { timeout: 300_000 },
  () => {
    const slowArm = `cmd:node ${join(root, "src/main.ts")} --binding ${join(root, "tests/support/slow-binding.ts")}`;
    const r = run([
      "run",
      join(root, "tests/scenarios/slow-settle.yaml"),
      "--pack",
      join(root, "tests/support/slow.pack.yaml"),
      "--backend",
      slowArm,
      "--record",
      "off",
    ]);
    assert.equal(r.status, 0, r.stdout + r.stderr);
  },
);

// At the runner's settle cap the step fails, and says why: the arm's reason
// (the page was still changing, and how recently) is in the failure.
test(
  "a page still redrawing at the settle cap fails with the arm's reason",
  { timeout: 300_000 },
  () => {
    const slowArm = `cmd:node ${join(root, "src/main.ts")} --binding ${join(root, "tests/support/slow-binding.ts")}`;
    const r = run([
      "run",
      join(root, "tests/scenarios/slow-settle.yaml"),
      "--pack",
      join(root, "tests/support/slow.pack.yaml"),
      "--backend",
      slowArm,
      "--record",
      "off",
      "--settle-cap",
      "3000",
    ]);
    assert.notEqual(r.status, 0, r.stdout + r.stderr);
    assert.match(
      r.stdout + r.stderr,
      /the page was still changing: it last changed \d+ ms before the wait ended/,
    );
  },
);
