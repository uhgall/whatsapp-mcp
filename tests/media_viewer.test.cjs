const test = require("node:test");
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const vm = require("node:vm");
const source = readFileSync(join(__dirname, "../src/whatsapp_mcp/static/media.js"), "utf8");
const settle = () => new Promise(setImmediate);

function viewer(data) {
  const elements = new Map();
  const get = id => {
    if (!elements.has(id)) elements.set(id, {
      addEventListener(type, handler) { this[type] = handler; },
      querySelectorAll() { return []; }
    });
    return elements.get(id);
  };
  const posts = [];
  const state = { approve: false, response: { status: "digested" } };
  vm.runInNewContext(source, {
    document: { getElementById: get },
    window: { confirm: () => state.approve },
    URLSearchParams, AbortController, setTimeout, clearTimeout,
    async fetch(path, opts) {
      if (opts.method === "POST") {
        posts.push([path, JSON.parse(opts.body)]);
        return { ok: true, json: async () => ({ result: state.response }) };
      }
      return { ok: true, json: async () => data };
    }
  });
  return { get, posts, state };
}

const earlier = { prompt_version: 7, short: "Old <receipt>", long: "Earlier details" };
const current = { prompt_version: 8, short: "New receipt", long: "New details" };

test("Saved summaries count once and display inline on All and the type tabs", async () => {
  const { get, posts } = viewer({
    items: [
      { message_id: 5 },
      { message_id: 4, previous_digests: [earlier, { ...earlier, prompt_version: 3, short: "Alternate" }] },
      { message_id: 3, digest: current, previous_digests: [earlier] }
    ],
    cost: { files: 3, digested: 1, spent_usd: 0.03 }
  });
  await settle();
  const grid = get("mediaGrid");
  assert.match(get("mediaCount").textContent, /2 of 3 files with a digest · 1 earlier/);
  assert.equal(get("jumpDigest").href, "#media-4");
  assert.match(grid.innerHTML, /Earlier digest<\/span>[^<]*<\/div><p>Old &lt;receipt&gt;<\/p>/);
  assert.match(grid.innerHTML, /New receipt.*Earlier digest/);
  assert.doesNotMatch(grid.innerHTML, /<receipt>|data-generate=/);
  get("mediaTabs").click({target: { closest: () => ({ dataset: { type: "image" } }) }});
  await settle();
  assert.match(grid.innerHTML, /<h3>Short<\/h3><p>Old &lt;receipt&gt;<\/p>/);
  assert.match(grid.innerHTML, /<h3>Long<\/h3><p>Earlier details<\/p>/);
  assert.match(grid.innerHTML, /<h3>Short<\/h3><p>New receipt<\/p>/);
  assert.equal(posts.length, 0);
});

test("An update requires confirmation and retains the earlier result on failure", async () => {
  const item = { message_id: 42, previous_digests: [earlier] };
  const { get, posts, state } = viewer({ configured: true, items: [item] });
  await settle();
  const grid = get("mediaGrid");
  const button = { dataset: { generate: "42" }, nextElementSibling: {} };
  grid.querySelector = () => button;
  const click = () => grid.click({ target: { closest: () => button } });
  assert.match(grid.innerHTML, /Update digest/);
  await click();
  assert.equal(posts.length, 0);
  state.approve = true;
  state.response = { status: "failed", note: "Provider unavailable" };
  await Promise.all([click(), click()]);
  assert.deepEqual(posts, [["/api/browse/tool", { name: "digest_media", arguments: { message_id: 42 } }]]);
  assert.equal(button.nextElementSibling.textContent, "Provider unavailable");
  assert.match(grid.innerHTML, /Old &lt;receipt&gt;/);
  item.digest = current;
  state.response = { status: "digested" };
  await click();
  assert.match(grid.innerHTML, /New receipt/);
  assert.match(grid.innerHTML, /Earlier digest/);
  assert.doesNotMatch(grid.innerHTML, /Update digest/);
  assert.equal(get("mediaCount").textContent, "1 of 1 file with a digest");
});

test("Files over the limit or unsupported explain why, while failures can be retried", async () => {
  const { get, posts } = viewer({
    configured: true, background_enabled: true, digest_max_bytes: 48 * 1024 ** 2,
    items: [
      { message_id: 1, digest_status: "too_large", previous_digests: [earlier] },
      { message_id: 2, digest_status: "unsupported" },
      { message_id: 3, digest_status: "retry_later" },
      { message_id: 4, digest_status: "upload_too_large" },
      { message_id: 5, digest: { ...current, upload_mime: "audio/flac", upload_bytes: 2097152 } }
    ]
  });
  await settle();
  const html = get("mediaGrid").innerHTML;
  assert.match(html, /Above the 48 MiB digest limit/);
  assert.match(html, /Old &lt;receipt&gt;/);
  assert.match(html, /This file type cannot be summarized/);
  assert.match(html, /Last attempt failed.*View errors/);
  assert.match(html, /provider’s upload limit. Upload skipped/);
  assert.match(html, /Optimized upload · FLAC · 2\.0 MiB/);
  assert.doesNotMatch(html, /data-generate="[124]"/);
  assert.match(html, /data-generate="3"/);
  assert.equal(posts.length, 0);
});
