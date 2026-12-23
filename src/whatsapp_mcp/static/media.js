(() => {
  const grid = document.getElementById("mediaGrid");
  const count = document.getElementById("mediaCount");
  const head = document.getElementById("evalHead");
  const tabs = document.getElementById("mediaTabs");
  let currentType = "";
  let offset = 0;
  let activeRequest;
  const status = document.getElementById("digestStatus");
  const jump = document.getElementById("jumpDigest");
  const generating = new Set();
  const prev = document.getElementById("prevPage");
  const next = document.getElementById("nextPage");

  function esc(s) {
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function fmtBytes(n) {
    const v = Number(n);
    if (!Number.isFinite(v) || v <= 0) return "";
    if (v < 1024) return v + " B";
    if (v < 1024 * 1024) return (v / 1024).toFixed(v < 10 * 1024 ? 1 : 0) + " KiB";
    return (v / (1024 * 1024)).toFixed(v < 10 * 1024 * 1024 ? 1 : 0) + " MiB";
  }

  function money(n) {
    const v = Number(n);
    if (!Number.isFinite(v)) return "$0";
    if (v === 0) return "$0";
    if (v < 0.01) return "$" + v.toFixed(4);
    return "$" + v.toFixed(2);
  }

  function when(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    return d.toLocaleString();
  }

  function preview(item) {
    const mime = (item.mime_type || "").toLowerCase();
    const kind = (item.message_type || "").toLowerCase();
    if (mime.startsWith("image/") && mime !== "image/heic" && mime !== "image/heif") {
      return '<div class="m-preview"><img src="' + esc(item.preview_url) + '" alt="" loading="lazy" /></div>';
    }
    if (mime.startsWith("audio/") || kind === "audio") {
      return '<div class="m-preview"><audio controls preload="none" src="' + esc(item.preview_url) + '"></audio></div>';
    }
    if (mime.startsWith("video/") || kind === "video" || kind === "gif") {
      return '<div class="m-preview"><video controls preload="metadata" src="' + esc(item.preview_url) + '"></video></div>';
    }
    const label = (item.message_type || item.filename || "file").toString().slice(0, 24);
    return '<div class="m-preview"><div class="m-file">' + esc(label) + "</div></div>";
  }

  function digestText(part) {
    if (!part) return "";
    if (typeof part === "string") return part;
    return part.text || part.what_it_is || part.rendered || part.title || "";
  }

  // The store returns earlier versions newest first. Only the viewer uses this
  // fallback. Never mark old output as validated or send it back to the cache.
  function displayItem(item) {
    const earlier = (item.previous_digests || []).filter(d => digestText(d.short) || digestText(d.long));
    if (item.digest && digestText(item.digest.short)) return { ...item, previous_digests: earlier };
    const first = earlier.shift();
    return {
      ...item,
      digest: first ? { ...first, earlier: true } : null,
      previous_digests: earlier
    };
  }

  function digestMeta(digest) {
    if (!digest) return "";
    const bits = [];
    if (digest.prompt_version != null && digest.prompt_version !== "") {
      bits.push("Prompt v" + digest.prompt_version);
    }
    if (digest.language) bits.push(digest.earlier ? digest.language : "Summary in " + digest.language);
    const otherLanguages = (digest.languages || []).filter(lang => lang !== digest.language);
    if (otherLanguages.length) bits.push("Translated from " + otherLanguages.join(", "));
    if (digest.model) bits.push(digest.model);
    if (digest.upload_mime) {
      const format = digest.upload_mime.split("/").pop().toUpperCase();
      const size = digest.upload_bytes ? " · " + fmtBytes(digest.upload_bytes) : "";
      bits.push("Optimized upload · " + format + size);
    }
    if (digest.configured_model && digest.configured_model !== digest.model) {
      bits.push("Requested " + digest.configured_model);
    }
    if (digest.prompt_kind === "zip_members") bits.push("Individual file summaries");
    if (!bits.length) return "";
    const badge = digest.earlier ? '<span class="earlier-badge">Earlier digest</span> ' : "";
    return '<div class="digest-src">' + badge + esc(bits.join(" · ")) + "</div>" + promptDetails(digest.prompt);
  }

  function promptDetails(prompt) {
    return prompt ? '<details class="digest-prompt"><summary>System prompt used</summary>' +
      '<pre class="prompt-box">' + esc(prompt) + '</pre></details>' : "";
  }

  function previousDigests(item) {
    return (item.previous_digests || []).map(d => {
      const label = ["Earlier digest", "v" + d.prompt_version, d.language, d.model].filter(Boolean).join(" · ");
      return '<details class="digest-prompt earlier"><summary>' + esc(label) + '</summary>' +
        '<p>May be incomplete. Excluded from search and agent replies.</p>' +
        '<strong>Short</strong><p>' + esc(d.short) + '</p>' +
        '<strong>Long</strong><p>' + esc(d.long) + '</p></details>';
    }).join("");
  }

  function digestBlock(digest) {
    if (!digest) {
      return '<div class="digest"><p class="pending">No saved digest yet.</p></div>';
    }
    const short = digest.short;
    const long = digest.long || "";
    const lead = digestText(short) || digestText(long);
    const longText = digestText(long);
    let html = '<div class="digest"><h3>' + (short ? "Short digest" : "Long digest") + '</h3>' + digestMeta(digest) +
      "<p>" + esc(lead) + "</p>";
    if (longText && longText !== lead) {
      html +=
        "<details><summary>Long digest</summary>" +
        "<p>" + esc(longText) + "</p>" +
        "</details>";
    }
    html += "</div>";
    return html;
  }

  function zipMemberCards(item) {
    const members = item.zip_members || [];
    if (!members.length) return "";
    return members.map((member) => {
      const short = member.short || member.digest;
      return (
        '<div class="digest zip-member">' +
          '<h3>from zip · ' + esc(member.path || "") + "</h3>" + promptDetails(member.system_prompt) +
          (short ? "<p>" + esc(digestText(short)) + "</p>" : "<p class=\"pending\">" + esc(member.note || "No current digest.") + "</p>") +
        "</div>"
      );
    }).join("");
  }

  function generateButton(item) {
    if (item.digest_status === "too_large") {
      return '<span class="digest-note">Above the ' + esc(fmtBytes(item.maxBytes)) + ' digest limit.</span>';
    }
    if (item.digest_status === "unsupported") {
      return '<span class="digest-note">This file type cannot be summarized.</span>';
    }
    if (item.digest_status === "upload_too_large") {
      return '<span class="digest-note">The encoded file exceeds the provider’s upload limit. Upload skipped.</span>';
    }
    const note = item.digest_status === "retry_later"
      ? '<span class="digest-note">Last attempt failed. <a href="/errors">View errors</a></span>' : "";
    if (!item.canGenerate) return note;
    const busy = generating.has(item.message_id);
    return note + '<button type="button" class="soft generate" data-generate="' + esc(item.message_id) + '"' +
      (busy ? " disabled" : "") + ">" +
      (busy ? "Generating…" : item.digest ? "Update digest" : "Generate digest") + "</button>" +
      '<span class="generate-error" role="alert"></span>';
  }

  grid.addEventListener("click", async event => {
    const button = event.target.closest("button[data-generate]");
    if (!button) return;
    const id = Number(button.dataset.generate);
    if (!Number.isSafeInteger(id) || id <= 0 || generating.has(id)) return;
    if (!window.confirm("Send this attachment or its extracted content and file metadata to OpenRouter for a digest? Charges may apply.")) return;
    generating.add(id);
    button.disabled = true;
    button.textContent = "Generating…";
    button.nextElementSibling.textContent = "";
    let error;
    try {
      const response = await fetch("/api/browse/tool", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Requested-With": "whatsapp-mcp-viewer" },
        body: JSON.stringify({ name: "digest_media", arguments: { message_id: id } })
      });
      const { result, error: detail } = await response.json();
      if (!response.ok || !["digested", "cached"].includes(result?.status)) {
        error = detail || result?.note || result?.error || "Digest unavailable. Check the attachment and try again.";
      }
    } catch {
      error = "Could not reach the server. Refresh to check whether the digest was saved.";
    } finally {
      generating.delete(id);
    }
    if (!error) return load();
    // The user may have switched tabs while this file was being processed.
    const visible = grid.querySelector('button[data-generate="' + id + '"]');
    if (visible) {
      visible.disabled = false;
      visible.textContent = "Retry digest";
      visible.nextElementSibling.textContent = error;
    }
  });

  function card(item) {
    const title = item.caption || item.filename || ("Message #" + item.message_id);
    const meta = [item.chat_name, item.sender_name, when(item.timestamp), fmtBytes(item.size_bytes)]
      .filter(Boolean)
      .join(" · ");
    return (
      '<article class="m-card" id="media-' + esc(item.message_id) + '">' +
        preview(item) +
        '<div class="m-body">' +
          '<div class="m-title">' + esc(title) + "</div>" +
          '<div class="m-meta">' + esc(meta) + "</div>" +
          '<div class="m-links"><a href="' + esc(item.download_url) + '">Download</a>' + generateButton(item) + '</div>' +
          digestBlock(item.digest) + previousDigests(item) +
          zipMemberCards(item) +
        "</div>" +
      "</article>"
    );
  }

  function column(label, part, sameAsShort) {
    let body;
    if (!part) body = '<p class="pending">No saved ' + esc(label.toLowerCase()) + ' digest yet.</p>';
    else if (sameAsShort) body = "<p>Same as the short digest.</p>";
    else body = "<p>" + esc(digestText(part)) + "</p>";
    return '<div class="eval-col"><h3>' + esc(label) + "</h3>" + body + "</div>";
  }

  function evalRow(item) {
    const title = item.caption || item.filename || ("Message #" + item.message_id);
    const meta = [item.chat_name, item.sender_name, when(item.timestamp), fmtBytes(item.size_bytes)]
      .filter(Boolean)
      .join(" · ");
    const digest = item.digest;
    const short = digest && digest.short;
    const long = digest && digest.long;
    const same = short && long && digestText(short) && digestText(short) === digestText(long);
    return (
      '<article class="eval-row" id="media-' + esc(item.message_id) + '">' +
        '<div>' +
          preview(item) +
          '<div class="eval-meta">' + esc(title) + "<br>" + esc(meta) + "</div>" +
          digestMeta(digest) + generateButton(item) +
        "</div>" +
        column("Short", short, false) +
        column("Long", long, same) +
        zipMembers(item) + previousDigests(item) +
      "</article>"
    );
  }

  function zipMembers(item) {
    const members = item.zip_members || (item.digest && item.digest.zip_members) || [];
    if (!members.length) return "";
    return members.map((member) => {
      const short = member.short || member.digest;
      const long = member.long || member.digest_detail;
      const note = member.note ? "<p>" + esc(member.note) + "</p>" : "";
      return (
        '<div class="zip-member">' +
          '<div class="eval-meta">from zip · ' + esc(member.path || "") + "</div>" +
          promptDetails(member.system_prompt) + note +
          column("Short", short, false) +
          column("Long", long, false) +
        "</div>"
      );
    }).join("");
  }

  function showHead(data, items) {
    const saved = items.filter(item => item.digest);
    const earlier = saved.filter(item => item.digest.earlier).length;
    count.textContent = saved.length + " of " + items.length + (items.length === 1 ? " file" : " files") +
      " with a digest" + (earlier ? " · " + earlier + " earlier" : "");
    jump.hidden = !saved.length || saved[0] === items[0];
    if (!jump.hidden) jump.href = "#media-" + saved[0].message_id;
    const notes = [];
    if (earlier) notes.push("Earlier digests may be incomplete. They appear here only, outside search and agent replies.");
    if (data.cost?.digested) {
      notes.push(money(data.cost.spent_usd) + " recorded for unique files with current digests on this page.");
    }
    head.hidden = !notes.length;
    head.textContent = notes.join(" ");
  }

  async function load() {
    if (activeRequest) activeRequest.abort();
    const controller = new AbortController();
    activeRequest = controller;
    count.textContent = "Loading…";
    status.textContent = "";
    head.hidden = jump.hidden = true;
    prev.disabled = next.disabled = true;
    const query = new URLSearchParams({offset: String(offset)});
    if (currentType) query.set("type", currentType);
    const notice = setTimeout(() => {
      if (controller !== activeRequest) return;
      status.textContent = "Waiting for WhatsApp data. Check for a macOS prompt for whatsapp-mcp-python. For access across restarts, run ./install.sh --permissions on this Mac.";
    }, 5000);
    let data;
    try {
      const res = await fetch("/api/media?" + query, {
        headers: { "X-Requested-With": "whatsapp-mcp-viewer" },
        signal: controller.signal
      });
      if (!res.ok) throw new Error("Could not load media");
      data = await res.json();
      if (controller !== activeRequest) return;
    } catch {
      if (controller !== activeRequest) return;
      count.textContent = "Could not load media";
      status.textContent = "Check the server and its access to WhatsApp data, then click Refresh.";
      grid.innerHTML = "";
      return;
    } finally {
      clearTimeout(notice);
      if (controller === activeRequest) activeRequest = null;
    }
    status.textContent = !data.configured ? "Add an OpenRouter key to generate digests." :
      data.background_enabled ? "Automatic digests enabled. Refresh to see newly processed files." :
      "Automatic digests are off. You can generate individual digests here with OpenRouter.";
    prev.disabled = offset === 0;
    next.disabled = !data.has_more;
    prev.onclick = () => { offset = Math.max(0, offset - data.limit); load(); };
    next.onclick = () => { offset += data.limit; load(); };
    const items = (data.items || []).map(item => ({
      ...displayItem(item), maxBytes: data.digest_max_bytes, canGenerate: data.configured && !item.digest?.short
    }));
    showHead(data, items);
    if (!items.length) {
      grid.className = "media-grid";
      grid.innerHTML = '<div class="m-empty">No downloaded media of this type on this Mac yet.</div>';
      return;
    }
    if (currentType) {
      grid.className = "eval-list";
      grid.innerHTML = items.map(evalRow).join("");
    } else {
      grid.className = "media-grid";
      grid.innerHTML = items.map(card).join("");
    }
  }

  tabs.addEventListener("click", (event) => {
    const button = event.target.closest("button");
    if (!button) return;
    offset = 0;
    currentType = button.dataset.type || "";
    for (const tab of tabs.querySelectorAll("button")) tab.classList.toggle("active", tab === button);
    load();
  });

  document.getElementById("refreshBtn").addEventListener("click", load);
  load();
})();
