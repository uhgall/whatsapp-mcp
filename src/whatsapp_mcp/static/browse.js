(function () {
  "use strict";

  let CATALOG = [];
  let active = "list_chats";
  let reqSeq = 0;
  let threadState = null; // { chat_id, chat_name, limit, offset, has_more }

  const $ = (id) => document.getElementById(id);

  function el(tag, attrs = {}, kids = []) {
    const n = document.createElement(tag);
    Object.entries(attrs).forEach(([k, v]) => {
      if (k === "className") n.className = v;
      else if (k === "text") n.textContent = v;
      else if (k.startsWith("on") && typeof v === "function") n.addEventListener(k.slice(2).toLowerCase(), v);
      else if (v != null && v !== false) n.setAttribute(k, v === true ? "" : v);
    });
    (Array.isArray(kids) ? kids : [kids]).forEach((c) => {
      if (c == null) return;
      n.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
    });
    return n;
  }

  function fmtTime(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    return d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
  }

  function fmtSize(bytes) {
    if (bytes == null) return "";
    if (bytes < 1024 * 1024) return Math.max(1, Math.round(bytes / 1024)) + " KB";
    return (bytes / (1024 * 1024)).toFixed(1) + " MB";
  }

  function setTitle(text) {
    $("threadTitle").textContent = text;
  }

  // The thread pane scrolls inside .main on wide screens and with the window on narrow ones.
  function scroller() {
    const main = document.querySelector(".main");
    return main.scrollHeight > main.clientHeight ? main : document.scrollingElement;
  }

  // ---------------------------------------------------------------- tools + form

  function renderToolList() {
    const root = $("toolList");
    root.replaceChildren();
    CATALOG.forEach((t) => {
      root.appendChild(el("button", {
        className: "tool" + (t.id === active ? " active" : ""),
        type: "button",
        onClick: () => { active = t.id; renderToolList(); renderForm(); },
      }, [
        el("span", { className: "name", text: t.label }),
        el("span", { className: "blurb", text: t.blurb }),
      ]));
    });
  }

  function readForm(tool, form) {
    const fd = new FormData(form);
    const args = {};
    tool.fields.forEach((f) => {
      if (f.type === "checkbox") { args[f.name] = fd.get(f.name) === "on"; return; }
      const raw = fd.get(f.name);
      if (raw == null || String(raw).trim() === "") return;
      const v = String(raw).trim();
      if (f.type === "number") {
        const n = Number(v);
        if (!Number.isNaN(n)) args[f.name] = n;
      } else {
        args[f.name] = v;
      }
    });
    return args;
  }

  function renderForm(presets = {}, { autoload = true } = {}) {
    const tool = CATALOG.find((t) => t.id === active);
    if (!tool) return;
    $("formTitle").textContent = tool.label;
    const card = $("formCard");
    card.replaceChildren(el("div", { className: "chip", text: "MCP · " + tool.id }));
    const form = el("form");
    tool.fields.forEach((f) => {
      const preset = presets[f.name] != null ? presets[f.name] : f.default;
      if (f.type === "checkbox") {
        form.appendChild(el("div", { className: "row" }, [
          el("label", { className: "chk" }, [el("input", { type: "checkbox", name: f.name, checked: !!preset }), f.label]),
        ]));
        return;
      }
      form.appendChild(el("label", { text: f.label + (f.required ? " *" : "") }));
      if (f.type === "select") {
        const s = el("select", { name: f.name });
        (f.options || []).forEach((o) => {
          const opt = el("option", { value: o, text: o });
          if (o === preset) opt.selected = true;
          s.appendChild(opt);
        });
        form.appendChild(s);
      } else {
        form.appendChild(el("input", {
          type: f.type || "text",
          name: f.name,
          value: preset != null ? String(preset) : "",
          required: !!f.required,
        }));
      }
    });
    form.appendChild(el("div", { className: "row form-actions" }, [el("button", { className: "run", type: "submit", text: "Run" })]));
    form.addEventListener("submit", (e) => {
      e.preventDefault();
      runTool(tool.id, readForm(tool, form));
    });
    card.appendChild(form);
    if (tool.id === "list_chats" && autoload) runTool("list_chats", readForm(tool, form));
  }

  function selectTool(id, presets = {}, opts = { autoload: false }) {
    active = id;
    renderToolList();
    renderForm(presets, opts);
  }

  // ---------------------------------------------------------------- API

  async function apiTool(name, args) {
    const res = await fetch("/api/browse/tool", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Requested-With": "whatsapp-mcp-viewer" },
      body: JSON.stringify({ name, arguments: args }),
    });
    let data;
    try { data = await res.json(); } catch (_) { data = { error: res.status + " " + res.statusText }; }
    return { res, data };
  }

  function showRaw(data) {
    $("rawJson").textContent = JSON.stringify(data, null, 2);
  }

  function renderMeta(name, data, ok) {
    const meta = $("resultMeta");
    meta.replaceChildren(el("span", { className: "chip", text: name }));
    if (!ok) { meta.appendChild(el("span", { className: "chip err", text: "error" })); return; }
    meta.appendChild(el("span", { className: "chip ok", text: (data.duration_ms || 0) + " ms" }));
    const r = data.result || {};
    if (r.mode) meta.appendChild(el("span", { className: "chip", text: "mode=" + r.mode + (r.sort ? " · " + r.sort : "") }));
    if (r.index_status === "building") {
      meta.appendChild(el("span", {
        className: "chip warn",
        text: "index building",
        title: "The full-text index is still being built in the background; this search used substring (LIKE) matching.",
      }));
    }
  }

  async function runTool(name, args) {
    const seq = ++reqSeq;
    const view = $("resultView");
    $("resultMeta").replaceChildren(el("span", { className: "chip", text: name }));
    view.replaceChildren(el("div", { className: "empty", text: "Loading…" }));
    try {
      const { res, data } = await apiTool(name, args);
      if (seq !== reqSeq) return;
      showRaw(data);
      const ok = res.ok && !data.error;
      renderMeta(name, data, ok);
      if (!ok) {
        view.replaceChildren(el("div", { className: "errbox", text: data.error || res.statusText }));
        setTitle("Error");
        return;
      }
      view.replaceChildren(renderResult(name, data.result, args));
      if (name === "get_messages" && !args.offset && !args.oldest_first) {
        const list = $("threadList");
        if (list && list.lastElementChild) list.lastElementChild.scrollIntoView({ block: "end" });
      }
    } catch (err) {
      if (seq !== reqSeq) return;
      view.replaceChildren(el("div", { className: "errbox", text: String(err) }));
    }
  }

  // ---------------------------------------------------------------- results

  function renderResult(name, result, args = {}) {
    const wrap = el("div");
    if (!result) {
      wrap.appendChild(el("div", { className: "empty", text: "Empty result" }));
      return wrap;
    }

    if (name === "list_chats" && Array.isArray(result.chats)) {
      threadState = null;
      setTitle("Chats");
      if (!result.chats.length) wrap.appendChild(el("div", { className: "empty", text: "No chats" }));
      result.chats.forEach((c) => {
        wrap.appendChild(el("button", { className: "chat", type: "button", onClick: () => openChat(c) }, [
          el("div", { className: "title", text: (c.name || c.jid || "Chat " + c.chat_id) + (c.unread_count ? " · " + c.unread_count + " unread" : "") }),
          el("div", { className: "preview", text: c.last_message_preview || c.chat_type || "" }),
        ]));
      });
      return wrap;
    }

    if (Array.isArray(result.messages)) {
      const fromSearch = name === "search_messages";
      const inThread = name === "get_messages" || name === "get_message_context";
      const list = el("div", { id: inThread ? "threadList" : null });

      if (name === "get_messages") {
        const chat = result.chat || {};
        threadState = {
          chat_id: args.chat_id || chat.chat_id,
          chat_name: chat.name || "Chat " + (args.chat_id || ""),
          limit: args.limit || 50,
          offset: args.offset || 0,
          has_more: !!result.has_more,
          args: Object.assign({}, args),
        };
        setTitle(threadState.chat_name);
        wrap.appendChild(threadToolbar());
      } else if (name === "get_message_context") {
        const chatName = (result.chat && (result.chat.chat_name || result.chat.name)) || "chat";
        setTitle("Around message · " + chatName);
        wrap.appendChild(el("div", { className: "ctx-banner", text: "Messages before and after #" + (result.target_message_id || "?") + " (highlighted)." }));
      } else if (fromSearch) {
        setTitle("Search results");
        threadState = null;
      }

      result.messages.forEach((m) => list.appendChild(renderMessage(m, { showAround: fromSearch, inThread })));
      if (!result.messages.length) list.appendChild(el("div", { className: "empty", text: "No messages" }));
      wrap.appendChild(list);
      return wrap;
    }

    if (Array.isArray(result.contacts)) {
      setTitle("Contacts");
      result.contacts.forEach((c) => {
        wrap.appendChild(el("div", { className: "msg" }, [
          el("div", { className: "who", text: c.name || c.push_name || "Contact" }),
          el("div", { className: "body", text: [c.phone_number, c.jid, c.lid].filter(Boolean).join(" · ") }),
          c.direct_chat_id ? el("div", { className: "actions" }, [
            el("button", { type: "button", text: "Open chat", onClick: () => openChat({ chat_id: c.direct_chat_id, name: c.name || c.push_name }) }),
          ]) : null,
        ]));
      });
      return wrap;
    }

    if (name === "get_media") {
      setTitle("Media");
      wrap.appendChild(renderMediaResult(result));
      return wrap;
    }

    if (name === "digest_media") {
      setTitle("Digest");
      wrap.appendChild(renderDigestResult(result));
      return wrap;
    }

    setTitle(name);
    wrap.appendChild(el("pre", { className: "raw", text: JSON.stringify(result, null, 2) }));
    return wrap;
  }

  function threadToolbar() {
    const bar = el("div", { className: "thread-tools", id: "threadTools" }, [
      el("button", { className: "soft", type: "button", text: "← Chats", onClick: () => selectTool("list_chats", {}, { autoload: true }) }),
      el("span", { className: "spacer" }),
    ]);
    if (threadState.has_more && !threadState.args.oldest_first) {
      bar.appendChild(el("button", { className: "soft", type: "button", text: "Load older", onClick: (e) => loadOlder(e.currentTarget) }));
    }
    return bar;
  }

  async function loadOlder(btn) {
    if (!threadState) return;
    const list = $("threadList");
    btn.disabled = true;
    btn.textContent = "Loading…";
    const nextOffset = threadState.offset + threadState.limit;
    const args = Object.assign({}, threadState.args, { offset: nextOffset });
    try {
      const { res, data } = await apiTool("get_messages", args);
      showRaw(data);
      if (!res.ok || data.error) throw new Error(data.error || res.statusText);
      const msgs = (data.result && data.result.messages) || [];
      const sc = scroller();
      const anchor = list.firstElementChild;
      const before = anchor ? anchor.getBoundingClientRect().top : 0;
      const frag = document.createDocumentFragment();
      msgs.forEach((m) => frag.appendChild(renderMessage(m, { inThread: true })));
      list.prepend(frag);
      if (anchor) sc.scrollTop += anchor.getBoundingClientRect().top - before;
      threadState.offset = nextOffset;
      threadState.has_more = !!data.result.has_more;
      if (threadState.has_more) {
        btn.disabled = false;
        btn.textContent = "Load older";
      } else {
        btn.remove();
      }
    } catch (err) {
      btn.disabled = false;
      btn.textContent = "Retry load older";
      btn.title = String(err.message || err);
    }
  }

  function openChat(c) {
    const args = { chat_id: c.chat_id, limit: 50 };
    selectTool("get_messages", args);
    runTool("get_messages", args);
  }

  // ---------------------------------------------------------------- media

  const INLINE_IMAGE = ["image/jpeg", "image/png", "image/gif", "image/webp", "image/heic"];

  function renderMediaResult(result) {
    const meta = result.media || {};
    const mime = result.mime_type || meta.mime_type || "";
    const status = result.status || meta.status || "";
    const card = el("div", { className: "media-card" });
    card.appendChild(el("div", {
      className: "meta-line",
      text: [
        meta.message_type || "media",
        meta.filename || "",
        mime,
        meta.size_bytes != null ? fmtSize(meta.size_bytes) : "",
        meta.is_thumbnail ? "thumbnail" : "",
      ].filter(Boolean).join(" · "),
    }));

    if (status === "not_downloaded" || status === "no_media" || !status) {
      card.appendChild(el("div", {
        className: "notice",
        text: result.note || meta.note || "This attachment isn't stored on this Mac. Open the chat in WhatsApp Desktop and tap the attachment to download it, then try again.",
      }));
      return card;
    }

    const preview = result.preview_url;
    if (INLINE_IMAGE.includes(mime)) {
      card.appendChild(el("img", { src: preview, alt: meta.caption || meta.filename || "image", loading: "lazy" }));
    } else if (mime.startsWith("audio/")) {
      card.appendChild(el("audio", { src: preview, controls: true, preload: "metadata" }));
    } else if (mime.startsWith("video/")) {
      card.appendChild(el("video", { src: preview, controls: true, preload: "metadata", playsinline: true }));
    } else if (mime === "application/pdf") {
      card.appendChild(el("iframe", { src: preview, title: "PDF preview", className: "pdf" }));
    } else if (!result.text_content) {
      card.appendChild(el("div", { className: "notice", text: "No inline preview for this file type — use Download." }));
    }
    if (meta.is_thumbnail && result.note) card.appendChild(el("div", { className: "notice", text: result.note }));

    const actions = el("div", { className: "file-actions" }, [
      el("a", { href: preview, target: "_blank", rel: "noopener", text: "Open in tab" }),
      el("a", { href: result.download_url, text: "Download" }),
    ]);
    if (meta.local_path && navigator.clipboard) {
      actions.appendChild(el("a", {
        href: "#", text: "Copy path",
        onClick: (e) => { e.preventDefault(); navigator.clipboard.writeText(meta.local_path); },
      }));
    }
    card.appendChild(actions);
    if (result.text_content) card.appendChild(el("pre", { className: "extract", text: result.text_content }));
    if (meta.caption) card.appendChild(el("div", { className: "caption", text: meta.caption }));
    return card;
  }

  function mediaButtonLabel(m) {
    const t = (m.message_type || "").toLowerCase();
    if (t === "image" || t === "sticker" || t === "gif") return "View image";
    if (t === "audio") return "Play audio";
    if (t === "video") return "Play video";
    if (t === "document") return "Open file";
    if (t === "link") return "Preview link";
    return "View media";
  }

  async function toggleInlineMedia(m, slot, btn) {
    if (slot.classList.contains("open")) {
      slot.classList.remove("open");
      slot.replaceChildren();
      btn.textContent = mediaButtonLabel(m);
      btn.classList.remove("open");
      return;
    }
    slot.classList.add("open");
    btn.classList.add("open");
    btn.textContent = "Hide";
    slot.replaceChildren(el("div", { className: "empty", text: "Loading attachment…" }));
    try {
      const { res, data } = await apiTool("get_media", { message_id: m.message_id });
      if (!res.ok || data.error) {
        slot.replaceChildren(el("div", { className: "errbox", text: data.error || "Failed to load media" }));
        return;
      }
      slot.replaceChildren(renderMediaResult(data.result));
      btn.scrollIntoView({ block: "nearest", behavior: "smooth" });
    } catch (err) {
      slot.replaceChildren(el("div", { className: "errbox", text: String(err) }));
    }
  }

  function renderMessage(m, { showAround = false, inThread = false } = {}) {
    const media = m.media || {};
    const type = (m.message_type || "").toLowerCase();
    const isMediaType = ["image", "video", "audio", "document", "sticker", "gif", "link"].includes(type);
    const hasMedia = !!(media.local_path || media.has_thumbnail || media.downloaded != null || media.url);
    const text = m.text
      || media.title
      || (media.downloaded === false ? "[not downloaded]" : null)
      || "[" + (m.message_type || "message") + "]";
    const who = (m.from_me ? "You" : m.sender_name || "Unknown") + (m.chat_name && !inThread ? " · " + m.chat_name : "");

    const slot = el("div", { className: "media-slot" });
    const actions = [];
    if (showAround) {
      actions.push(el("button", {
        type: "button", text: "Around this", title: "Show the messages before and after this search hit",
        onClick: () => runTool("get_message_context", { message_id: m.message_id, before_count: 8, after_count: 8 }),
      }));
    }
    if (hasMedia || isMediaType) {
      const btn = el("button", {
        type: "button", text: mediaButtonLabel(m), title: "Expand or collapse the attachment here in the thread",
        onClick: () => toggleInlineMedia(m, slot, btn),
      });
      actions.push(btn);
      actions.push(el("button", {
        type: "button", text: "Digest", title: "Summarize this attachment with OpenRouter",
        onClick: () => runDigest(m, slot, btn),
      }));
    }
    if (m.chat_id && !inThread) {
      actions.push(el("button", { type: "button", text: "Open chat", onClick: () => openChat({ chat_id: m.chat_id, name: m.chat_name }) }));
    }

    const body = el("div", { className: "body" }, [
      isMediaType ? el("span", { className: "type-pill", text: m.message_type }) : null,
      text,
    ]);
    return el("div", { className: "msg" + (m.from_me ? " me" : "") + (m.is_target ? " target" : "") }, [
      el("div", { className: "who" }, [el("span", { text: who }), el("span", { text: fmtTime(m.timestamp) || "#" + m.message_id })]),
      body,
      actions.length ? el("div", { className: "actions" }, actions) : null,
      slot,
    ]);
  }


  async function runDigest(m, slot, mediaBtn) {
    slot.classList.add("open");
    slot.replaceChildren(el("div", { className: "empty", text: "Digesting attachment…" }));
    try {
      const { res, data } = await apiTool("digest_media", { message_id: m.message_id, short_words: 100 });
      if (!res.ok || data.error) {
        slot.replaceChildren(el("div", { className: "errbox", text: data.error || "Digest failed" }));
        return;
      }
      slot.replaceChildren(renderDigestResult(data.result));
      if (mediaBtn) mediaBtn.scrollIntoView({ block: "nearest", behavior: "smooth" });
    } catch (err) {
      slot.replaceChildren(el("div", { className: "errbox", text: String(err) }));
    }
  }

  function renderDigestFields(fields, label) {
    const wrap = el("div", { className: "digest-block" });
    if (label) wrap.appendChild(el("div", { className: "meta-line", text: label }));
    wrap.appendChild(el("div", { className: "body", text: fields.title || fields.rendered || "Digest" }));
    if (fields.what_it_is) wrap.appendChild(el("div", { className: "notice", text: fields.what_it_is }));
    const pts = fields.key_points || [];
    if (pts.length) {
      const ul = el("ul", { className: "digest-points" });
      pts.forEach((p) => ul.appendChild(el("li", { text: p })));
      wrap.appendChild(ul);
    }
    const extras = [];
    if ((fields.entities || []).length) extras.push("Entities: " + fields.entities.join(", "));
    if ((fields.numbers || []).length) extras.push("Numbers: " + fields.numbers.join(", "));
    if (extras.length) wrap.appendChild(el("div", { className: "meta-line", text: extras.join(" · ") }));
    return wrap;
  }

  function renderDigestResult(result) {
    const card = el("div", { className: "media-card" });
    const status = result.status || "";
    if (status === "not_downloaded" || status === "no_media" || status === "too_large" || status === "unsupported" || status === "failed") {
      card.appendChild(el("div", { className: "notice", text: result.note || result.error || status }));
      return card;
    }
    card.appendChild(el("div", {
      className: "meta-line",
      text: [
        "digest",
        status === "cached" ? "cached" : "fresh",
        result.kind || "",
        result.model || "",
        result.short_words != null ? ("short ~" + result.short_words + " words") : "",
        result.latency_ms != null ? (Math.round(result.latency_ms) + " ms") : "",
        result.cost_usd != null ? ("$" + Number(result.cost_usd).toFixed(4)) : "",
      ].filter(Boolean).join(" · "),
    }));
    const short = result.short || result.fields;
    const long = result.long;
    if (short) card.appendChild(renderDigestFields(short, "Short"));
    if (long) card.appendChild(renderDigestFields(long, "Detailed"));
    return card;
  }

  // ---------------------------------------------------------------- boot

  async function boot() {
    try {
      const res = await fetch("/api/browse/catalog", { headers: { "X-Requested-With": "whatsapp-mcp-viewer" } });
      const data = await res.json();
      CATALOG = data.tools || [];
    } catch (err) {
      $("resultView").replaceChildren(el("div", { className: "errbox", text: "Could not load tool list: " + err }));
      return;
    }
    renderToolList();
    renderForm();
  }

  boot();
})();
