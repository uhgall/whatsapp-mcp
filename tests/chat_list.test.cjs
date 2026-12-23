const test = require("node:test");
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const vm = require("node:vm");

function createElement(tag) {
  return {
    tag, children: [],
    appendChild(child) { this.children.push(child); },
    addEventListener(type, handler) { this[type] = handler; },
    set innerHTML(_) { assert.fail("Chat data must be rendered as text"); }
  };
}

function find(node, name) {
  if (node.className === name) return [node.textContent];
  return node.children.flatMap(child => find(child, name));
}

const window = {};
const script = readFileSync(join(__dirname, "../src/whatsapp_mcp/static/chat-list.js"), "utf8");
vm.runInNewContext(script, { window, document: { createElement } });
const when = "2026-12-20T07:00:00Z";
const page = {
  columns: ["chat_id", "name", "chat_type", "last_activity", "unread_count", "members", "more_members", "messages"],
  message_columns: ["timestamp", "sender", "text"],
  archived_ids: [8],
  rows: [[8, "Weekend", "group", when, 2, ["Ada", "Sam"], 5, [[when, "Me", "Yes"], [when, "Ada", "<img>"]]]]
};

test("Browse renders the roster and all messages, and opens the right chat", () => {
  let id;
  const card = window.renderChatList(page, chat => { id = chat.chat_id; }).children[0];
  assert.equal(card.tag, "button");
  card.click();
  assert.equal(id, 8);
  assert.deepEqual(find(card, "chat-members"), ["Ada, Sam (+5 more)"]);
  assert.deepEqual(find(card, "chat-type"), ["group", "Archived"]);
  assert.deepEqual(find(card, "chat-unread"), ["2 unread"]);
  assert.deepEqual(find(card, "chat-sender"), ["Me", "Ada"]);
  assert.deepEqual(find(card, "chat-text"), ["Yes", "<img>"]);
  assert.equal(find(card, "chat-time").length, 2);
  const later = page.rows[0].slice();
  later[3] = "2026-12-20T08:00:00Z";
  const updated = window.renderChatList({ ...page, rows: [later] });
  assert.match(find(updated, "chat-time").at(-1), /Last activity/);
});

test("The log distinguishes empty, omitted and historical previews", () => {
  const row = page.rows[0].slice(0, -1);
  const empty = window.renderChatList({ ...page, rows: [[...row, []]] });
  assert.equal(empty.children[0].tag, "article");
  assert.match(find(empty, "chat-note")[0], /No substantive/);
  const directory = window.renderChatList({ columns: page.columns.slice(0, -1), rows: [row] });
  assert.deepEqual(find(directory, "chat-note"), []);
  assert.match(find(directory, "chat-time")[0], /Last activity/);
  const old = window.renderChatList({
    chats: ["protocol", "reaction 👍", "Meet at six"].map(last_message_preview => ({ chat_id: 7, last_message_preview }))
  });
  assert.deepEqual(find(old, "chat-text"), ["Meet at six"]);
  assert.equal(find(old, "chat-note").length, 2);
  assert.deepEqual(find(window.renderChatList({ ...page, rows: [] }), "chat-note"), ["No matching chats."]);
});

test("Cards keep captions separate from descriptions and handle photos without either", () => {
  const row = page.rows[0].slice(0, -1);
  const messages = [
    [when, "Alex", "Here is the map.", 83, "image", "Park <img>"],
    [when, "Me", "", 84, "image", "A sunset"],
    [when, "Alex", "Bill.pdf", 85, "document", null],
  ];
  const cards = window.renderChatList({
    ...page, message_columns: [...page.message_columns, "message_id", "message_type", "attachment_description"],
    rows: [[...row, messages]]
  });
  assert.deepEqual(find(cards, "chat-text"), [
    "Here is the map.", 'Attached: Photo of: "Park <img>" (short digest)',
    'Attached: Photo of: "A sunset" (short digest)', "Bill.pdf", "Attached: Document"
  ]);
  assert.match(find(cards, "chat-time")[0], /#83$/);
});
