const test = require("node:test");
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const vm = require("node:vm");

function createElement(tag) {
  return {
    tag, children: [], dataset: {}, classList: { toggle() {} },
    setAttribute(key, value) { this[key] = value; },
    appendChild(child) { this.children.push(child); },
    append(...nodes) { this.children.push(...nodes); },
    replaceChildren(...nodes) { this.children = nodes; },
    querySelectorAll(tag) {
      return this.children.flatMap(child => child.tag === tag ? [child] : child.querySelectorAll(tag));
    },
    addEventListener(name, listener) { this[name] = listener; },
    set innerHTML(_) { assert.fail("Responses must be displayed literally"); }
  };
}

function viewer(texts) {
  const window = {};
  const copied = [];
  const file = join(__dirname, "../src/whatsapp_mcp/static/response.js");
  vm.runInNewContext(readFileSync(file, "utf8"), {
    window, document: { createElement }, setTimeout() {},
    navigator: { clipboard: { writeText: value => copied.push(value) } }
  });
  const root = createElement("div");
  const readable = createElement("div");
  const source = { text: "<img src=x>", message_id: 42 };
  window.mountResponse(root, { source, readable, texts });
  const tab = mode => root.querySelectorAll("button").find(b => b.dataset.mode === mode);
  return { root, tab, readable, copied, source };
}

test("compare and copy exact ordered blocks, including markup, Unicode and whitespace", async () => {
  const texts = ["  <img src=x onerror=alert(1)>\r\n#42 🎶\n", '{"literal":true}\n '];
  const { root, tab, readable, copied, source } = viewer(texts);
  assert.equal(readable.hidden, false);
  tab("compare").click();
  const expected = [...texts, JSON.stringify(source, null, 2)];
  assert.equal(readable.hidden, true);
  assert.deepEqual(root.querySelectorAll("pre").map(el => el.textContent), expected);
  for (const button of root.querySelectorAll("button").filter(b => b.className === "wire-copy")) {
    await button.click();
  }
  assert.deepEqual(copied, expected);
  tab("text").click();
  assert.deepEqual(root.querySelectorAll("pre").map(el => el.textContent), texts);
  tab("readable").click();
  assert.equal(readable.hidden, false);
});

test("legacy responses cannot claim to have captured agent text", () => {
  const { root, tab, source } = viewer(null);
  assert.equal(tab("compare"), undefined);
  assert.equal(tab("text"), undefined);
  tab("json").click();
  assert.equal(root.querySelectorAll("pre")[0].textContent, JSON.stringify(source, null, 2));
});
