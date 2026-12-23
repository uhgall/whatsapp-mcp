(() => {
  const list = document.getElementById("errList");
  const tabs = document.getElementById("handledTabs");
  let which = "open";

  function esc(s) {
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function when(ts) {
    const n = Number(ts);
    if (!Number.isFinite(n) || n <= 0) return "";
    return new Date(n * 1000).toLocaleString();
  }

  function card(item) {
    const times = Number(item.occurrence_count) || 1;
    const badge = times > 1 ? '<span class="err-badge">' + times + " times, including duplicates</span>" : "";
    const dupes = (item.dupes || [])
      .map((dupe) => {
        const mid = dupe.message_id ? "message " + dupe.message_id : "no message";
        return "<li>duplicate · " + esc(mid) + " · " + esc(when(dupe.created_at)) + "</li>";
      })
      .join("");
    const dupeList = dupes ? '<ul class="err-dupes">' + dupes + "</ul>" : "";
    const detail = item.detail
      ? "<details><summary>Detail</summary><pre class=\"err-detail\">" + esc(item.detail) + "</pre></details>"
      : "";
    const resolution = item.handled_by === "digest" ? "Resolved automatically · Digest saved" : "Marked handled";
    const handled = item.handled ? " · " + resolution + " " + when(item.handled_at) : "";
    const label = item.handled ? "Reopen" : "Mark handled";
    const next = item.handled ? "false" : "true";
    const mid = item.message_id ? "message " + item.message_id + " · " : "";
    return (
      '<article class="err-card">' +
        '<div class="err-top">' +
          '<div>' +
            '<div class="err-summary">' + esc(item.summary) + badge + "</div>" +
            '<div class="err-meta">' + esc(mid) + "last seen " + esc(when(item.last_seen) + handled) + "</div>" +
          "</div>" +
          '<button type="button" class="ghost" data-id="' + esc(item.id) + '" data-handled="' + next + '">' +
            label +
          "</button>" +
        "</div>" +
        detail +
        dupeList +
      "</article>"
    );
  }

  async function load() {
    list.innerHTML = '<div class="err-empty">Loading…</div>';
    const res = await fetch("/api/errors?handled=" + encodeURIComponent(which), {
      headers: { "X-Requested-With": "whatsapp-mcp-viewer" },
    });
    if (!res.ok) {
      list.innerHTML = '<div class="err-empty">The error log did not load.</div>';
      return;
    }
    const data = await res.json();
    const items = data.items || [];
    if (!items.length) {
      list.innerHTML = '<div class="err-empty">' + (which === "open" ? "No open errors." : "Nothing in this list.") + "</div>";
      return;
    }
    list.innerHTML = items.map(card).join("");
  }

  list.addEventListener("click", async (event) => {
    const button = event.target.closest("button[data-id]");
    if (!button) return;
    button.disabled = true;
    const res = await fetch("/api/errors/handled", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Requested-With": "whatsapp-mcp-viewer",
      },
      body: JSON.stringify({ id: Number(button.dataset.id), handled: button.dataset.handled === "true" }),
    });
    if (!res.ok) button.disabled = false;
    else load();
  });

  tabs.addEventListener("click", (event) => {
    const button = event.target.closest("button");
    if (!button) return;
    which = button.dataset.handled || "open";
    for (const tab of tabs.querySelectorAll("button")) tab.classList.toggle("active", tab === button);
    load();
  });

  document.getElementById("refreshBtn").addEventListener("click", load);
  load();
})();
