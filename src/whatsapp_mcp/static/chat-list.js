// Browse and the audit viewer use the same cards. Historical audit events keep their original JSON.
window.attachmentLabel = function attachmentLabel(kind, described) {
  const label = {image: "Photo", video: "Video", audio: "Audio", document: "Document",
                 gif: "GIF", sticker: "Sticker", contact: "Contact"}[kind] || "File";
  const of = described && ["image", "video", "gif", "sticker"].includes(kind);
  return "Attached: " + label + (of ? " of" : "");
};

window.renderChatList = (() => {
  "use strict";

  function unpack(columns, row) {
    return Object.fromEntries(columns.map((key, index) => [key, row[index]]));
  }

  const time = new Intl.DateTimeFormat(undefined, {
    year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit"
  });
  function dateLabel(timestamp) {
    const d = new Date(timestamp);
    return timestamp && Number.isFinite(d.getTime()) ? time.format(d) : "";
  }

  function span(parent, className, text) {
    const node = document.createElement("span");
    node.className = className;
    if (text) node.textContent = text;
    parent.appendChild(node);
    return node;
  }

  return function renderChatList(result, openChat) {
    const list = document.createElement("div");
    list.className = "chat-list";
    const legacy = !Array.isArray(result.rows);
    const chats = legacy ? result.chats : result.rows.map(row => unpack(result.columns, row));
    const archived = new Set(result.archived_ids || []);
    if (!chats.length) span(list, "chat-note", "No matching chats.");
    for (const chat of chats) {
      const card = document.createElement(openChat ? "button" : "article");
      card.className = "chat-card";
      if (openChat) {
        card.type = "button";
        card.addEventListener("click", () => openChat(chat));
      }
      const head = span(card, "chat-head");
      span(head, "chat-name", chat.name || "Unnamed chat");
      span(head, "chat-type", chat.chat_type);
      if (chat.unread_count) span(head, "chat-unread", chat.unread_count + " unread");
      if (chat.archived || archived.has(chat.chat_id)) span(head, "chat-type", "Archived");
      span(head, "chat-id", "#" + chat.chat_id);
      if (chat.members?.length) {
        const more = chat.more_members ? " (+" + chat.more_members + " more)" : "";
        const members = chat.members.map((name, i) => {
          const jid = chat.member_jids?.[i];
          return jid ? name + " (" + jid + ")" : name;
        });
        span(card, "chat-members", members.join(", ") + more);
      }
      let lastPreviewTime = "";
      if (legacy) {
        const text = chat.last_message_preview || "";
        if (text && !/^(protocol|reaction(\s.*)?)$/i.test(text)) span(card, "chat-text", text);
        else span(card, "chat-note", "No readable preview in this saved response.");
      } else if (chat.messages?.length) {
        for (const row of chat.messages) {
          const m = unpack(result.message_columns, row);
          const line = span(card, "chat-line");
          lastPreviewTime = dateLabel(m.timestamp);
          span(line, "chat-time", lastPreviewTime + (m.message_id ? " · #" + m.message_id : ""));
          span(line, "chat-sender", m.sender);
          if (m.text) span(line, "chat-text", m.text);
          // Older events already have the media label in the preview text.
          if ("attachment_description" in m &&
              (m.attachment_description || ["image", "video", "audio", "document", "gif", "sticker", "contact"].includes(m.message_type))) {
            const digest = m.attachment_description;
            const label = window.attachmentLabel(m.message_type, digest);
            span(line, "chat-text", digest ? label + ": " + JSON.stringify(digest) + " (short digest)" : label);
          }
        }
      } else if (Array.isArray(chat.messages)) {
        span(card, "chat-note", "No substantive messages stored locally.");
      }
      const activity = dateLabel(chat.last_activity || chat.last_message_date);
      if (activity && activity !== lastPreviewTime) span(card, "chat-time", "Last activity · " + activity);
      list.appendChild(card);
    }
    return list;
  };
})();
