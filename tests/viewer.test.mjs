import { expect, test } from "bun:test";
import { readdir } from "node:fs/promises";
import { createRequire } from "node:module";
import { join, resolve } from "node:path";
import { pathToFileURL } from "node:url";

const checkout = process.env.CROWDRAW_VIEWER_REPO;
if (!checkout) {
  throw new Error("Set CROWDRAW_VIEWER_REPO to a crow.sg viewer checkout with its dependencies installed.");
}
const root = resolve(checkout);
const viewer = join(root, "components/apps/crowdraw/viewer");
const moduleURL = (name) => pathToFileURL(join(viewer, name)).href;
const { readDocument, decodeDocument } = await import(moduleURL("document.ts"));
const { Compositor, CpuBackend } = await import(moduleURL("composite.ts"));
const { straightPixels } = await import(moduleURL("output.ts"));
const sharp = createRequire(join(root, "package.json"))("sharp");
const examples = new URL("../examples/", import.meta.url);
const archives = (await readdir(examples)).filter((name) => name.endsWith(".crowdraw")).sort();
expect(archives.length).toBeGreaterThanOrEqual(3);

for (const name of archives) {
  test(`${name} matches the crow.sg viewer byte for byte`, async () => {
    const parsed = await readDocument(Bun.file(new URL(name, examples)));
    const doc = await decodeDocument(parsed, 256 * 1024 * 1024, false);
    const { width, height } = doc.artwork;
    const compositor = new Compositor(new CpuBackend(width, height), doc);
    const actual = Buffer.from(straightPixels(compositor.render()));
    const preview = new URL(name.replace(/\.crowdraw$/, ".png"), examples).pathname;
    const { data, info } = await sharp(preview).ensureAlpha().raw().toBuffer({ resolveWithObject: true });
    expect([info.width, info.height, info.channels]).toEqual([width, height, 4]);
    if (!actual.equals(data)) {
      let maxDelta = 0;
      let different = 0;
      for (let i = 0; i < data.length; i++) {
        const delta = Math.abs(data[i] - actual[i]);
        different += Number(delta !== 0);
        maxDelta = Math.max(maxDelta, delta);
      }
      throw new Error(`${different} RGBA bytes differ. Maximum channel delta is ${maxDelta}.`);
    }
  });
}
