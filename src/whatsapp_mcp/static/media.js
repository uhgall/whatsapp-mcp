(() => {
  const grid = document.getElementById("mediaGrid");
  const count = document.getElementById("mediaCount");
  const head = document.getElementById("evalHead");
  const tabs = document.getElementById("mediaTabs");
  let currentType = "";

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
    if (v < 1024 * 1024) return (v / 1024).toFixed(v < 10 * 1024 ? 1 : 0) + " KB";
    return (v / (1024 * 1024)).toFixed(v < 10 * 1024 * 1024 ? 1 : 0) + " MB";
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

  function digestMeta(digest) {
    if (!digest) return "";
    const bits = [];
    if (digest.prompt_version != null && digest.prompt_version !== "") {
      bits.push("Prompt v" + digest.prompt_version);
    }
    if (digest.model) bits.push(digest.model);
    if (!bits.length) return "";
    return '<div class="digest-src">' + esc(bits.join(" · ")) + "</div>";
  }

  function digestBlock(digest) {
    if (!digest || !digest.short) {
      return '<div class="digest"><p class="pending">No digest yet.</p></div>';
    }
    const short = digest.short;
    const long = digest.long || "";
    const lead = digestText(short);
    const longText = digestText(long);
    let html = '<div class="digest"><h3>Short digest</h3>' + digestMeta(digest) +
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
          '<h3>from zip · ' + esc(member.path || "") + "</h3>" +
          (short ? "<p>" + esc(digestText(short)) + "</p>" : "<p class=\"pending\">" + esc(member.note || "No digest yet.") + "</p>") +
        "</div>"
      );
    }).join("");
  }

  function card(item) {
    const title = item.caption || item.filename || ("Message #" + item.message_id);
    const meta = [item.chat_name, item.sender_name, when(item.timestamp), fmtBytes(item.size_bytes)]
      .filter(Boolean)
      .join(" · ");
    return (
      '<article class="m-card">' +
        preview(item) +
        '<div class="m-body">' +
          '<div class="m-title">' + esc(title) + "</div>" +
          '<div class="m-meta">' + esc(meta) + "</div>" +
          '<div class="m-links"><a href="' + esc(item.download_url) + '">Download</a></div>' +
          digestBlock(item.digest) +
          zipMemberCards(item) +
        "</div>" +
      "</article>"
    );
  }

  function column(label, part, sameAsShort) {
    let body;
    if (!part) body = '<p class="pending">No digest yet.</p>';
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
      '<article class="eval-row">' +
        '<div>' +
          preview(item) +
          '<div class="eval-meta">' + esc(title) + "<br>" + esc(meta) + "</div>" +
          digestMeta(digest) +
        "</div>" +
        column("Short", short, false) +
        column("Long", long, same) +
        zipMembers(item) +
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
          note +
          column("Short", short, false) +
          column("Long", long, false) +
        "</div>"
      );
    }).join("");
  }

  function showHead(data) {
    if (!data.prompt) {
      head.hidden = true;
      head.innerHTML = "";
      return;
    }
    const cost = data.cost || {};
    const note = data.prompt_note ? '<p class="eval-note">' + esc(data.prompt_note) + "</p>" : "";
    const pdf = data.prompt_pdf
      ? '<h2>PDF prompt</h2><pre class="prompt-box">' + esc(data.prompt_pdf) + "</pre>"
      : "";
    const zip = data.prompt_zip
      ? '<h2>Zip prompt</h2><pre class="prompt-box">' + esc(data.prompt_zip) + "</pre>"
      : "";
    head.hidden = false;
    const version = data.prompt_version != null ? " · v" + data.prompt_version : "";
    head.innerHTML =
      "<h2>Prompt" + esc(version) + "</h2>" +
      note +
      '<p class="eval-cost">' +
        esc(String(cost.digested || 0)) + " of " + esc(String(cost.files || 0)) +
        " files digested · " + esc(money(cost.spent_usd)) + " spent · " +
        esc(money(cost.avg_usd)) + " average" +
      "</p>" +
      '<pre class="prompt-box">' + esc(data.prompt) + "</pre>" +
      pdf +
      zip;
  }

  async function load() {
    count.textContent = "Loading…";
    const query = currentType ? "?type=" + encodeURIComponent(currentType) : "?limit=24";
    const res = await fetch("/api/media" + query, { headers: { "X-Requested-With": "whatsapp-mcp-viewer" } });
    if (!res.ok) {
      count.textContent = "Could not load media";
      grid.innerHTML = '<div class="m-empty">The media list did not load.</div>';
      head.hidden = true;
      return;
    }
    const data = await res.json();
    const items = data.items || [];
    const ready = items.filter((it) => it.digest && it.digest.short).length;
    count.textContent = items.length + (items.length === 1 ? " file" : " files") + " · " + ready + " with a digest";
    showHead(data);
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
    currentType = button.dataset.type || "";
    for (const tab of tabs.querySelectorAll("button")) tab.classList.toggle("active", tab === button);
    load();
  });

  document.getElementById("refreshBtn").addEventListener("click", load);
  load();
})();
