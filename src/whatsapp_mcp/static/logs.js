(() => {
  const state = {
    hours: 24,
    agentId: "",
    action: "",
    status: "",
    mediaOnly: false,
    mediaScope: "window", // "window" | "all"
    query: "",
    limit: 50,
    offset: 0,
    live: true,
    timer: null,
    expandedIds: new Set(),
    viewModes: new Map(), // eventId -> "readable" | "json"
    agentColors: new Map(),
    agentNames: new Map(),
    mediaByKey: new Map(),
    lastStats: null,
    lastEvents: null,
    allMediaOpen: false,
    allMediaQuery: "",
    allMediaType: "",
    allMediaOffset: 0,
    allMediaItems: [],
    allMediaHasMore: false,
    toastTimer: null,
    lastRevokedPayload: null,
  };

  const PALETTE = [
    "#22c55e", "#38bdf8", "#f59e0b", "#a78bfa",
    "#f472b6", "#2dd4bf", "#fb923c", "#60a5fa",
    "#a3e635", "#e879f9"
  ];

  function colorForAgent(agentId, agentName) {
    const key = (agentName || agentId || "").toLowerCase();
    if (key.includes("chatgpt") || key.includes("openai")) return "#10b981";
    if (key.includes("claude")) return "#f59e0b";
    if (key.includes("cursor")) return "#38bdf8";
    if (key.includes("muse")) return "#a78bfa";
    if (key.includes("gemini")) return "#60a5fa";
    if (state.agentColors.has(agentId)) return state.agentColors.get(agentId);
    let h = 0;
    for (let i = 0; i < agentId.length; i++) h = ((h << 5) - h + agentId.charCodeAt(i)) | 0;
    const c = PALETTE[Math.abs(h) % PALETTE.length];
    state.agentColors.set(agentId, c);
    return c;
  }

  function esc(s) {
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function fmtBytes(n) {
    if (!n || n <= 0) return "0 B";
    if (n < 1024) return n + " B";
    if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
    return (n / (1024 * 1024)).toFixed(2) + " MB";
  }

  function fmtNum(n) {
    return Number(n || 0).toLocaleString();
  }

  function fmtRel(iso) {
    if (!iso) return "—";
    const diff = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
    if (diff < 5) return "just now";
    if (diff < 60) return Math.floor(diff) + "s ago";
    if (diff < 3600) return Math.floor(diff / 60) + "m ago";
    if (diff < 86400) return Math.floor(diff / 3600) + "h ago";
    return Math.floor(diff / 86400) + "d ago";
  }

  function fmtLocalTime(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    const sameDay = d.toDateString() === new Date().toDateString();
    if (sameDay) {
      return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
    }
    return d.toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
  }

  function sourceLabel(src) {
    const map = {
      oauth: "OAuth",
      mcp_client_info: "MCP Client",
      header: "Header",
      user_agent: "User-Agent",
      stdio: "stdio",
      unknown: "Unidentified",
    };
    return map[src] || src;
  }

  function actionClass(action, kind) {
    if (kind === "resource") return "resource";
    if (action === "get_media" || action === "media_url_fetch" || kind === "media") return "media";
    if (action.startsWith("search_")) return "search";
    if (action === "get_stats" || action === "get_recent_activity") return "stats";
    return "";
  }

  function initials(name) {
    const parts = (name || "?").trim().split(/[\s_-]+/).filter(Boolean);
    if (parts.length >= 2) return (parts[0][0] + parts[1][0]).toUpperCase();
    return (name || "?").slice(0, 2).toUpperCase();
  }

  function highlightJson(obj) {
    const raw = typeof obj === "string" ? obj : JSON.stringify(obj, null, 2);
    const safe = esc(raw);
    return safe.replace(
      /("(\\u[a-zA-Z0-9]{4}|\\[^u]|[^\\"])*"(\s*:)?|\b(true|false|null)\b|-?\d+(?:\.\d*)?(?:[eE][+\-]?\d+)?)/g,
      (match) => {
        let cls = "jn";
        if (/^"/.test(match)) {
          cls = /:$/.test(match) ? "jk" : "js";
        } else if (/true|false|null/.test(match)) {
          cls = "jb";
        }
        return '<span class="' + cls + '">' + match + "</span>";
      }
    );
  }

  async function apiGet(path) {
    const res = await fetch(path, { credentials: "same-origin" });
    if (res.status === 401) {
      window.location.href = "/logs/login";
      throw new Error("Unauthorized");
    }
    if (!res.ok) throw new Error("HTTP " + res.status);
    return res.json();
  }

  async function refreshAll() {
    try {
      const hParam = state.hours > 0 ? "hours=" + encodeURIComponent(state.hours) : "";
      const evParams = new URLSearchParams();
      if (state.hours > 0) evParams.set("hours", String(state.hours));
      if (state.agentId) evParams.set("agent_id", state.agentId);
      if (state.action) evParams.set("action", state.action);
      if (state.status) evParams.set("status", state.status);
      if (state.mediaOnly) evParams.set("media_only", "1");
      if (state.query.trim()) evParams.set("q", state.query.trim());
      evParams.set("limit", String(state.limit));
      evParams.set("offset", String(state.offset));

      const mgParams = new URLSearchParams();
      if (state.mediaScope === "window" && state.hours > 0) {
        mgParams.set("hours", String(state.hours));
      }
      mgParams.set("limit", "12");

      const [stats, eventsData, mediaGallery] = await Promise.all([
        apiGet("/api/logs/stats" + (hParam ? "?" + hParam : "")),
        apiGet("/api/logs?" + evParams.toString()),
        apiGet("/api/logs/media-gallery?" + mgParams.toString()),
      ]);

      state.lastStats = stats;
      state.lastEvents = eventsData;
      renderStats(stats);
      renderMediaGallery(mediaGallery || {});
      renderEvents(eventsData);
      document.getElementById("lastUpdated").textContent = "Updated " + new Date().toLocaleTimeString();
      if (stats.db_path) {
        document.getElementById("dbPathLabel").textContent = stats.db_path.replace(/^\/Users\/[^/]+/, "~");
      }
    } catch (err) {
      console.error("Failed to refresh audit log:", err);
    }
  }

  function renderStats(stats) {
    const ov = stats.overview || {};
    document.getElementById("kpiCalls").textContent = fmtNum(ov.total_calls);
    document.getElementById("kpiCallsSub").innerHTML =
      '<span class="ok">' + fmtNum(ov.ok_calls) + ' ok</span> · ' +
      '<span class="' + (ov.error_calls > 0 ? "err" : "") + '">' + fmtNum(ov.error_calls) + " errors</span>";

    document.getElementById("kpiAgents").textContent = fmtNum(ov.active_agents);
    document.getElementById("kpiAgentsSub").textContent =
      ov.last_event ? "Last call " + fmtRel(ov.last_event) : "No activity yet";

    document.getElementById("kpiItems").textContent = fmtNum(ov.total_items_returned);
    document.getElementById("kpiBytesSub").textContent = fmtBytes(ov.total_response_bytes) + " payload served";

    document.getElementById("kpiLatency").textContent = (ov.avg_duration_ms ?? 0).toFixed(1) + " ms";
    document.getElementById("kpiHealthSub").innerHTML =
      '<span class="' + ((ov.success_rate ?? 100) >= 95 ? "ok" : "err") + '">' +
      (ov.success_rate ?? 100).toFixed(1) + "% success</span>";

    // Sync agent colors & dropdowns
    const agents = stats.agents || [];
    state.agentNames.clear();
    agents.forEach((a) => {
      const c = colorForAgent(a.agent_id, a.agent_name);
      state.agentColors.set(a.agent_id, c);
      state.agentNames.set(a.agent_id, a.agent_name);
    });

    document.getElementById("agentCountPill").textContent =
      agents.length + (agents.length === 1 ? " agent" : " agents");

    const clearChip = document.getElementById("clearAgentFilter");
    if (state.agentId) {
      clearChip.style.display = "inline-flex";
      document.getElementById("activeAgentLabel").textContent =
        state.agentNames.get(state.agentId) || state.agentId;
    } else {
      clearChip.style.display = "none";
    }

    // Agent dropdown
    const aSel = document.getElementById("agentSelect");
    const prevA = state.agentId;
    aSel.innerHTML = '<option value="">All Agents</option>' +
      agents.map((a) =>
        '<option value="' + esc(a.agent_id) + '">' + esc(a.agent_name) + " (" + a.calls + ")</option>"
      ).join("");
    aSel.value = prevA;

    // Action dropdown
    const actSel = document.getElementById("actionSelect");
    const prevAct = state.action;
    const actions = stats.actions || [];
    actSel.innerHTML = '<option value="">All Tools &amp; Resources</option>' +
      actions.map((ac) =>
        '<option value="' + esc(ac.action) + '">' + esc(ac.action) + " (" + ac.calls + ")</option>"
      ).join("");
    actSel.value = prevAct;

    // Per-Agent cards
    const grid = document.getElementById("agentsGrid");
    if (!agents.length) {
      grid.innerHTML =
        '<div class="agent-card" style="grid-column:1/-1;cursor:default">' +
        '<div class="empty" style="padding:18px 10px"><h3>No agent calls recorded in this timeframe</h3>' +
        '<p>Connect ChatGPT, Claude, Cursor, or any MCP client and run a query to see per-agent stats here.</p></div></div>';
    } else {
      grid.innerHTML = agents.map((a) => {
        const c = state.agentColors.get(a.agent_id) || "#22c55e";
        const selected = state.agentId === a.agent_id ? " selected" : "";
        const m = a.meta || {};
        const detailSub = [
          sourceLabel(a.agent_source),
          m.mcp_client_version ? "v" + m.mcp_client_version : null,
          m.redirect_host || null,
          m.transport || null,
        ].filter(Boolean).join(" · ");

        const chips = (a.top_actions || []).slice(0, 4).map((t) =>
          '<span class="tool-chip">' + esc(t.action) + "<b>" + t.count + "</b></span>"
        ).join("");

        return (
          '<div class="agent-card' + selected + '" style="--agent-color:' + c + '" data-agent-id="' + esc(a.agent_id) + '">' +
            '<div class="agent-top">' +
              '<div class="agent-id-wrap">' +
                '<div class="avatar">' + esc(initials(a.agent_name)) + '</div>' +
                '<div style="min-width:0">' +
                  '<div class="agent-name" title="' + esc(a.agent_name) + '">' + esc(a.agent_name) + '</div>' +
                  '<div class="agent-sub" title="' + esc(detailSub) + '">' + esc(detailSub) + '</div>' +
                '</div>' +
              '</div>' +
              '<div class="agent-calls">' +
                '<div class="num">' + fmtNum(a.calls) + '</div>' +
                '<div class="lbl">' + a.share_pct + '%</div>' +
              '</div>' +
            '</div>' +
            '<div class="bar-track"><div class="bar-fill" style="width:' + Math.max(3, a.share_pct) + '%"></div></div>' +
            '<div class="agent-metrics">' +
              '<div><div class="am-k">Items</div><div class="am-v">' + fmtNum(a.items_returned) + '</div></div>' +
              '<div><div class="am-k">Data</div><div class="am-v">' + fmtBytes(a.response_bytes) + '</div></div>' +
              '<div><div class="am-k">Avg</div><div class="am-v">' + a.avg_duration_ms + 'ms</div></div>' +
              '<div><div class="am-k">Errors</div><div class="am-v' + (a.error_calls > 0 ? " err" : "") + '">' + fmtNum(a.error_calls) + '</div></div>' +
            '</div>' +
            '<div class="tool-chips">' + chips + '</div>' +
            '<div class="agent-foot">' +
              '<span>Last seen ' + esc(fmtRel(a.last_seen)) + '</span>' +
              '<span>' + (state.agentId === a.agent_id ? "Filtered ✓" : "Click to filter") + '</span>' +
            '</div>' +
          '</div>'
        );
      }).join("");

      grid.querySelectorAll(".agent-card[data-agent-id]").forEach((el) => {
        el.addEventListener("click", () => {
          const aid = el.getAttribute("data-agent-id");
          state.agentId = state.agentId === aid ? "" : aid;
          state.offset = 0;
          refreshAll();
        });
      });
    }

    renderTimeline(stats.timeline || [], agents);
  }

  function renderTimeline(buckets, agents) {
    const svg = document.getElementById("chartSvg");
    const legend = document.getElementById("chartLegend");
    const tooltip = document.getElementById("chartTooltip");
    const wrap = document.getElementById("chartWrap");

    legend.innerHTML = agents.slice(0, 6).map((a) =>
      '<span class="legend-item"><span class="legend-swatch" style="background:' +
      (state.agentColors.get(a.agent_id) || "#22c55e") + '"></span>' + esc(a.agent_name) + "</span>"
    ).join("");

    if (!buckets.length) {
      svg.innerHTML = "";
      return;
    }

    document.getElementById("axisStart").textContent = fmtLocalTime(buckets[0].start_iso);
    document.getElementById("axisMid").textContent = fmtLocalTime(buckets[Math.floor(buckets.length / 2)].start_iso);
    document.getElementById("axisEnd").textContent = fmtLocalTime(buckets[buckets.length - 1].end_iso);

    const W = 960, H = 110, padTop = 8, padBot = 4;
    const maxVal = Math.max(1, ...buckets.map((b) => b.total));
    const slotW = W / buckets.length;
    const barW = Math.max(8, slotW - 10);
    const agentOrder = agents.map((a) => a.agent_id);

    let htmlSvg =
      '<line x1="0" y1="' + (H - padBot) + '" x2="' + W + '" y2="' + (H - padBot) + '" stroke="var(--border)" stroke-width="1"/>' +
      '<line x1="0" y1="' + (H / 2) + '" x2="' + W + '" y2="' + (H / 2) + '" stroke="var(--border)" stroke-dasharray="3 4" stroke-width="1"/>';

    buckets.forEach((b, i) => {
      const x = i * slotW + (slotW - barW) / 2;
      let yCursor = H - padBot;
      const byAgent = b.by_agent || {};
      const keys = agentOrder.filter((k) => byAgent[k] > 0);
      Object.keys(byAgent).forEach((k) => { if (!keys.includes(k) && byAgent[k] > 0) keys.push(k); });

      if (b.total === 0) {
        htmlSvg += '<rect x="' + x.toFixed(1) + '" y="' + (H - padBot - 2) + '" width="' + barW.toFixed(1) + '" height="2" rx="1" fill="var(--border)" opacity="0.6"/>';
      } else {
        keys.forEach((aid) => {
          const cnt = byAgent[aid] || 0;
          const segH = Math.max(3, (cnt / maxVal) * (H - padTop - padBot));
          yCursor -= segH;
          const col = state.agentColors.get(aid) || "#22c55e";
          htmlSvg += '<rect x="' + x.toFixed(1) + '" y="' + Math.max(padTop, yCursor).toFixed(1) + '" width="' + barW.toFixed(1) + '" height="' + segH.toFixed(1) + '" rx="2.5" fill="' + col + '" opacity="0.92"/>';
        });
      }
      // Invisible hover hitbox for this bucket
      htmlSvg += '<rect class="bucket-hit" data-idx="' + i + '" x="' + (i * slotW).toFixed(1) + '" y="0" width="' + slotW.toFixed(1) + '" height="' + H + '" fill="transparent" style="cursor:crosshair"/>';
    });

    svg.innerHTML = htmlSvg;

    svg.querySelectorAll(".bucket-hit").forEach((rect) => {
      rect.addEventListener("mouseenter", (e) => {
        const b = buckets[Number(rect.getAttribute("data-idx"))];
        if (!b) return;
        const lines = ['<div style="font-weight:700;margin-bottom:3px">' + esc(fmtLocalTime(b.start_iso)) + " – " + esc(fmtLocalTime(b.end_iso)) + "</div>"];
        lines.push('<div>Total: <b>' + b.total + '</b></div>');
        Object.entries(b.by_agent || {}).forEach(([aid, cnt]) => {
          const col = state.agentColors.get(aid) || "#22c55e";
          const nm = state.agentNames.get(aid) || aid;
          lines.push('<div style="display:flex;align-items:center;gap:5px"><span style="width:7px;height:7px;border-radius:2px;background:' + col + ';display:inline-block"></span>' + esc(nm) + ": <b>" + cnt + "</b></div>");
        });
        tooltip.innerHTML = lines.join("");
        tooltip.style.opacity = "1";
      });
      rect.addEventListener("mousemove", (e) => {
        const r = wrap.getBoundingClientRect();
        let left = e.clientX - r.left + 12;
        if (left + 190 > r.width) left = e.clientX - r.left - 190;
        tooltip.style.left = Math.max(4, left) + "px";
        tooltip.style.top = "6px";
      });
      rect.addEventListener("mouseleave", () => {
        tooltip.style.opacity = "0";
      });
    });
  }

  const ICON_DOWNLOAD =
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
    '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/>' +
    '<polyline points="7 10 12 15 17 10"/>' +
    '<line x1="12" y1="15" x2="12" y2="3"/></svg>';

  const ICON_TRASH =
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
    '<polyline points="3 6 5 6 21 6"/>' +
    '<path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/>' +
    '<path d="M10 11v6"/><path d="M14 11v6"/>' +
    '<path d="M9 6V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"/></svg>';

  function showToast(msg, undoPayload = null) {
    const el = document.getElementById("toast");
    const msgEl = document.getElementById("toastMsg");
    const undoBtn = document.getElementById("toastUndoBtn");
    msgEl.textContent = msg;
    state.lastRevokedPayload = undoPayload;
    undoBtn.style.display = undoPayload ? "inline-flex" : "none";
    el.classList.add("show");
    clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(() => {
      el.classList.remove("show");
      state.lastRevokedPayload = null;
    }, 5500);
  }

  function buildMediaCardHtml(item) {
    const mkey = item.media_key || (item.content_hash ? "h:" + item.content_hash : "m:" + item.message_id);
    state.mediaByKey.set(mkey, item);
    const isImg = item.mime_type && item.mime_type.startsWith("image/");
    const thumbQ = item.is_thumbnail ? "?thumbnail=1" : "";
    const previewHref = "/api/logs/media/" + encodeURIComponent(item.message_id) + thumbQ;
    const downloadHref = "/api/logs/media/" + encodeURIComponent(item.message_id) + "?download=1";
    const openUrl = isImg ? ("/api/logs/media/" + encodeURIComponent(item.message_id)) : (item.media_url || downloadHref);

    const thumbHtml = isImg
      ? '<img src="' + previewHref + '" alt="Media" loading="lazy" />'
      : '<div class="mg-file-icon">' + esc((item.message_type || "file").slice(0, 12)) + "</div>";
    const counts = [];
    if (item.tool_calls > 0) counts.push(item.tool_calls + " tool");
    if (item.url_fetches > 0) counts.push(item.url_fetches + " view" + (item.url_fetches === 1 ? "" : "s"));
    const badge = counts.join(" · ") || "media";
    const title = item.caption || item.filename || ("Message #" + item.message_id);
    const chats = Array.isArray(item.chat_names) && item.chat_names.length ? item.chat_names : (item.chat_name ? [item.chat_name] : []);
    const chatLabel = chats.length > 1 ? (chats[0] + " (+" + (chats.length - 1) + " chats)") : (chats[0] || "");
    const sub = [chatLabel, item.sender_name, item.size_bytes ? fmtBytes(item.size_bytes) : null].filter(Boolean).join(" · ");
    const agentsText = (item.agents || []).slice(0, 2).join(", ") || fmtRel(item.last_accessed);

    return (
      '<div class="mg-card" data-mkey="' + esc(mkey) + '" title="Click to filter feed to this media">' +
        '<div class="mg-thumb">' +
          thumbHtml +
          '<span class="mg-badge">' + esc(badge) + '</span>' +
          '<div class="mg-corner-actions">' +
            '<a class="mg-corner-btn" href="' + downloadHref + '" download title="Download original file" aria-label="Download">' + ICON_DOWNLOAD + '</a>' +
            '<button type="button" class="mg-corner-btn danger" data-delete-key="' + esc(mkey) + '" title="Revoke public link everywhere &amp; remove from log" aria-label="Delete and revoke">' + ICON_TRASH + '</button>' +
          '</div>' +
        '</div>' +
        '<div class="mg-body">' +
          '<div class="mg-title">' + esc(title) + '</div>' +
          '<div class="mg-sub" title="' + esc(chats.join(", ")) + '">' + esc(sub) + '</div>' +
          '<div class="mg-foot">' +
            '<span title="' + esc(item.last_accessed || "") + '">' + esc(agentsText) + '</span>' +
            '<span class="mg-foot-links">' +
              '<a href="' + esc(openUrl) + '" target="_blank" rel="noopener noreferrer">Open ↗</a>' +
            '</span>' +
          '</div>' +
        '</div>' +
      '</div>'
    );
  }

  function bindMediaCardEvents(container, { closeModalOnSelect = false } = {}) {
    container.querySelectorAll(".mg-card[data-mkey]").forEach((card) => {
      card.addEventListener("click", (e) => {
        if (e.target.closest("a")) return;
        const mkey = card.getAttribute("data-mkey");
        const item = state.mediaByKey.get(mkey);
        if (!item) return;
        const filterVal = item.content_hash || String(item.message_id || "");
        searchInput.value = filterVal;
        state.query = filterVal;
        searchClear.classList.add("show");
        state.offset = 0;
        if (closeModalOnSelect) closeAllMediaModal();
        refreshAll();
      });
    });
    container.querySelectorAll("button[data-delete-key]").forEach((btn) => {
      btn.addEventListener("click", async (e) => {
        e.stopPropagation();
        const mkey = btn.getAttribute("data-delete-key");
        const item = state.mediaByKey.get(mkey);
        if (!item) return;
        btn.disabled = true;
        await deleteAndRevokeMedia(item);
      });
    });
  }

  function renderMediaGallery(data) {
    const sec = document.getElementById("mediaGallerySection");
    const grid = document.getElementById("mediaGallery");
    const pill = document.getElementById("mediaCountPill");
    const moreBar = document.getElementById("mediaMoreBar");
    const showAllInlineBtn = document.getElementById("mediaShowAllInlineBtn");
    const openAllBtn = document.getElementById("openAllMediaBtn");
    const revokedBtn = document.getElementById("revokedPillBtn");

    const items = data.items || [];
    const total = Number(data.total ?? items.length);
    const totalAll = Number(data.total_all_time ?? total);
    const revokedCount = Number(data.revoked_count ?? 0);

    if (totalAll === 0 && revokedCount === 0) {
      sec.style.display = "none";
      grid.innerHTML = "";
      return;
    }
    sec.style.display = "block";

    if (revokedCount > 0) {
      revokedBtn.style.display = "inline-flex";
      revokedBtn.textContent = revokedCount + " revoked";
    } else {
      revokedBtn.style.display = "none";
    }

    if (state.mediaScope === "all") {
      pill.textContent = fmtNum(total) + (total === 1 ? " item (all time)" : " items (all time)");
    } else {
      pill.textContent =
        fmtNum(total) + " in window" + (totalAll > total ? " · " + fmtNum(totalAll) + " all time" : "");
    }
    openAllBtn.textContent = "View all media (" + fmtNum(totalAll) + ")";

    if (!items.length) {
      grid.innerHTML =
        '<div class="mg-empty-bar" style="grid-column:1/-1">' +
          '<span>No media accessed in this time window, but <b>' + fmtNum(totalAll) + '</b> item(s) exist across all time.</span>' +
          '<button type="button" class="btn" id="mgSwitchAllBtn">Show all ' + fmtNum(totalAll) + ' items</button>' +
        '</div>';
      moreBar.style.display = "none";
      const sw = document.getElementById("mgSwitchAllBtn");
      if (sw) sw.addEventListener("click", () => openAllMediaModal());
      return;
    }

    grid.innerHTML = items.map(buildMediaCardHtml).join("");
    bindMediaCardEvents(grid, { closeModalOnSelect: false });

    if (data.has_more || totalAll > items.length) {
      moreBar.style.display = "flex";
      showAllInlineBtn.textContent = "View all " + fmtNum(totalAll) + " media items →";
    } else {
      moreBar.style.display = "none";
    }
  }

  async function fetchAllMediaPage({ reset = false } = {}) {
    if (reset) {
      state.allMediaOffset = 0;
      state.allMediaItems = [];
    }
    const params = new URLSearchParams();
    params.set("limit", "60");
    params.set("offset", String(state.allMediaOffset));
    if (state.allMediaQuery.trim()) params.set("q", state.allMediaQuery.trim());
    if (state.allMediaType) params.set("type", state.allMediaType);

    const data = await apiGet("/api/logs/media-gallery?" + params.toString());
    const batch = data.items || [];
    state.allMediaItems = reset ? batch : state.allMediaItems.concat(batch);
    state.allMediaOffset = state.allMediaItems.length;
    state.allMediaHasMore = Boolean(data.has_more);

    const pill = document.getElementById("allMediaCountPill");
    pill.textContent = fmtNum(data.total || 0) + ((data.total || 0) === 1 ? " item" : " items");

    const grid = document.getElementById("allMediaGrid");
    if (!state.allMediaItems.length) {
      grid.innerHTML =
        '<div class="empty" style="grid-column:1/-1"><h3>No media found</h3>' +
        '<p>Try clearing your search or media type filter.</p></div>';
    } else {
      grid.innerHTML = state.allMediaItems.map(buildMediaCardHtml).join("");
      bindMediaCardEvents(grid, { closeModalOnSelect: true });
    }

    const loadMoreBar = document.getElementById("allMediaLoadMoreBar");
    loadMoreBar.style.display = state.allMediaHasMore ? "flex" : "none";
  }

  function openAllMediaModal() {
    state.allMediaOpen = true;
    document.getElementById("allMediaModal").classList.add("open");
    fetchAllMediaPage({ reset: true });
  }

  function closeAllMediaModal() {
    state.allMediaOpen = false;
    document.getElementById("allMediaModal").classList.remove("open");
  }

  async function deleteAndRevokeMedia(item) {
    const label = item.caption || item.filename || item.chat_name || ("Message #" + item.message_id);
    const payload = {
      content_hash: item.content_hash || null,
      message_id: item.message_id || null,
      label,
    };
    const res = await fetch("/api/logs/media/delete", {
      method: "POST",
      credentials: "same-origin",
      headers: {
        "Content-Type": "application/json",
        "X-Requested-With": "whatsapp-mcp-viewer",
      },
      body: JSON.stringify(payload),
    });
    if (res.ok) {
      const data = await res.json();
      const undoRef = {
        content_hash: (data.revoked_hashes && data.revoked_hashes[0]) || item.content_hash || null,
        message_id: item.message_id || null,
      };
      showToast("Public link revoked everywhere & removed from log", undoRef);
      await refreshAll();
      if (state.allMediaOpen) await fetchAllMediaPage({ reset: true });
    }
  }

  async function unrevokeMedia(payload) {
    const res = await fetch("/api/logs/media/unrevoke", {
      method: "POST",
      credentials: "same-origin",
      headers: {
        "Content-Type": "application/json",
        "X-Requested-With": "whatsapp-mcp-viewer",
      },
      body: JSON.stringify(payload),
    });
    return res.ok;
  }

  async function openRevokedModal() {
    const modal = document.getElementById("revokedModal");
    const body = document.getElementById("revokedListBody");
    body.innerHTML = '<div style="color:var(--text-muted);font-size:12.5px">Loading…</div>';
    modal.classList.add("open");
    const data = await apiGet("/api/logs/media/revoked");
    const items = data.items || [];
    if (!items.length) {
      body.innerHTML = '<div class="empty" style="padding:20px"><h3>No revoked links</h3><p>All signed media URLs are currently active.</p></div>';
      return;
    }
    body.innerHTML = items.map((r, idx) => {
      const subParts = [
        r.content_hash ? ("sha256:" + r.content_hash.slice(0, 12)) : null,
        r.message_ids && r.message_ids.length ? (r.message_ids.length + " ref" + (r.message_ids.length === 1 ? "" : "s")) : null,
        "Revoked " + fmtLocalTime(r.revoked_at_iso),
      ].filter(Boolean).join(" · ");
      return (
        '<div class="revoked-row">' +
          '<div style="min-width:0"><div class="mg-title">' + esc(r.label || "Revoked media") + '</div><div style="font-size:11px;color:var(--text-dim)">' + esc(subParts) + '</div></div>' +
          '<button type="button" class="btn" data-rev-idx="' + idx + '">Restore</button>' +
        '</div>'
      );
    }).join("");
    body.querySelectorAll("button[data-rev-idx]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const entry = items[Number(btn.getAttribute("data-rev-idx"))];
        if (!entry) return;
        btn.disabled = true;
        if (await unrevokeMedia({ content_hash: entry.content_hash || null, message_id: entry.message_id || null })) {
          await refreshAll();
          await openRevokedModal();
        }
      });
    });
  }

  function closeRevokedModal() {
    document.getElementById("revokedModal").classList.remove("open");
  }

  function hasReadableView(ev) {
    if (ev.status !== "ok") return true;
    const r = ev.response;
    if (!r || typeof r !== "object") return false;
    if ((ev.action === "get_media" || ev.action === "media_url_fetch") && (r.media_metadata || r.message_id)) return true;
    if (Array.isArray(r.messages) || Array.isArray(r.chats) || Array.isArray(r.contacts)) return true;
    if (ev.action === "get_stats" || ev.action === "get_chat_info") return true;
    return false;
  }

  function renderReadableResponse(ev) {
    if (ev.status !== "ok") {
      return '<div class="err-box">' + esc(ev.error_message || ev.response_summary || "Error") + "</div>";
    }
    const r = ev.response;
    if (!r || typeof r !== "object") {
      return '<pre class="json-view">' + esc(String(r)) + "</pre>";
    }

    // get_media & media_url_fetch readable view with inline image preview & signed URL link!
    if ((ev.action === "get_media" || ev.action === "media_url_fetch") && (r.media_metadata || r.message_id)) {
      const m = r.media_metadata || r;
      const previewInfo = m.inline_preview_resized && m.inline_preview_bytes != null
        ? fmtBytes(m.inline_preview_bytes) + " (downscaled from " + fmtBytes(m.size_bytes) + ")"
        : "";
      const rows = [
        ["status", m.status || "ok"],
        ["chat", m.chat_name],
        ["sender", m.sender_name],
        ["type", (m.message_type || "media") + (m.is_thumbnail ? " (thumbnail)" : "")],
        ["mime_type", m.mime_type || "—"],
        ["filename", m.filename || "—"],
        ["size", m.size_bytes != null ? fmtBytes(m.size_bytes) : "—"],
        ["vision_preview", previewInfo],
        ["caption", m.caption || "—"],
        ["note", m.note || ""],
      ].filter(([, v]) => v !== "" && v != null);

      let out = '<div class="kv-list">' + rows.map(([k, v]) =>
        '<div class="kv-k">' + esc(k) + '</div><div class="kv-v">' + esc(v) + "</div>"
      ).join("") + "</div>";

      if (m.message_id && (m.status === "ok" || m.status == null)) {
        const expLabel = m.media_url
          ? (m.media_url_expires_at ? ("Expires " + fmtLocalTime(m.media_url_expires_at)) : "Permanent signed URL")
          : (m.media_url_revoked ? "Signed URL revoked" : "Local media");
        const dlHref = "/api/logs/media/" + encodeURIComponent(m.message_id) + "?download=1";
        const openLink = m.media_url
          ? '<a href="' + esc(m.media_url) + '" target="_blank" rel="noopener noreferrer">Open full-res ↗</a>'
          : (m.mime_type && m.mime_type.startsWith("image/")
              ? '<a href="/api/logs/media/' + encodeURIComponent(m.message_id) + '" target="_blank" rel="noopener noreferrer">Open full-res ↗</a>'
              : "");
        out +=
          '<div class="media-link-bar">' +
            '<span>' + esc(expLabel) + '</span>' +
            '<span style="display:inline-flex;align-items:center;gap:12px">' +
              '<a href="' + dlHref + '" download>Download ↓</a>' +
              openLink +
            '</span>' +
          '</div>';
      }

      const isImg = m.mime_type && m.mime_type.startsWith("image/");
      if ((m.status === "ok" || m.status == null) && isImg && m.message_id) {
        const thumbQ = m.is_thumbnail ? "?thumbnail=1" : "";
        out +=
          '<div class="media-preview">' +
            '<img src="/api/logs/media/' + encodeURIComponent(m.message_id) + thumbQ + '" alt="Media preview" loading="lazy" />' +
          "</div>";
      }

      // Also show extracted text block if present (TXT / vCard / DOCX)
      const blocks = Array.isArray(r.blocks) ? r.blocks : [];
      if (blocks.length >= 2 && blocks[1].type === "text" && typeof blocks[1].text === "string") {
        out += '<div style="margin-top:10px;font-size:11px;font-weight:700;color:var(--text-muted);text-transform:uppercase">Extracted Text</div>' +
          '<pre class="json-view" style="margin-top:6px;padding:8px;background:var(--bg-elev-2);border-radius:8px;border:1px solid var(--border)">' +
          esc(blocks[1].text.slice(0, 4000)) + "</pre>";
      }
      return out;
    }

    // Message list (get_messages, search_messages, get_message_context)
    if (Array.isArray(r.messages)) {
      if (!r.messages.length) return '<div style="color:var(--text-muted);font-size:12.5px">No messages returned.</div>';
      const header = r.chat && (r.chat.name || r.chat.chat_name)
        ? '<div style="font-size:12px;font-weight:700;margin-bottom:8px;color:var(--text-muted)">Chat: ' + esc(r.chat.name || r.chat.chat_name) + "</div>"
        : "";
      return header + '<div class="msg-feed">' + r.messages.slice(0, 60).map((m) => {
        const cls = (m.from_me ? " from-me" : "") + (m.is_target ? " target" : "");
        const chatTag = m.chat_name ? ' <span class="pill">' + esc(m.chat_name) + "</span>" : "";
        const typeTag = m.message_type && m.message_type !== "text"
          ? ' <span class="pill">' + esc(m.message_type) + "</span>"
          : "";
        return (
          '<div class="msg-card' + cls + '">' +
            '<div class="msg-meta">' +
              '<div><span class="msg-sender">' + esc(m.sender_name || "Unknown") + "</span>" + chatTag + typeTag + "</div>" +
              '<div>' + esc(m.timestamp ? fmtLocalTime(m.timestamp) : "") + " · #" + esc(m.message_id) + "</div>" +
            "</div>" +
            '<div class="msg-text">' + esc(m.text || (m.media ? "[" + m.message_type + "]" : "(empty)")) + "</div>" +
          "</div>"
        );
      }).join("") + (r.messages.length > 60 ? '<div style="font-size:11px;color:var(--text-dim);text-align:center">Showing first 60 of ' + r.messages.length + " messages (switch to Raw JSON for all)</div>" : "") + "</div>";
    }

    // get_recent_activity (chats with nested messages)
    if (ev.action === "get_recent_activity" && Array.isArray(r.chats)) {
      if (!r.chats.length) return '<div style="color:var(--text-muted);font-size:12.5px">No recent messages in window.</div>';
      return '<div class="msg-feed">' + r.chats.map((c) => {
        const msgsHtml = (c.messages || []).slice(0, 10).map((m) =>
          '<div style="margin-top:4px;font-size:12.5px"><b>' + esc(m.sender_name) + ':</b> ' + esc(m.text || "[" + m.message_type + "]") + "</div>"
        ).join("");
        return (
          '<div class="msg-card">' +
            '<div class="msg-meta"><span class="msg-sender">' + esc(c.chat_name) + '</span><span>' + (c.messages || []).length + " msg(s)</span></div>" +
            msgsHtml +
          "</div>"
        );
      }).join("") + "</div>";
    }

    // list_chats
    if (Array.isArray(r.chats)) {
      if (!r.chats.length) return '<div style="color:var(--text-muted);font-size:12.5px">No chats returned.</div>';
      return '<div class="msg-feed">' + r.chats.slice(0, 40).map((c) =>
        '<div class="msg-card">' +
          '<div class="msg-meta">' +
            '<div><span class="msg-sender">' + esc(c.name) + '</span> <span class="pill">' + esc(c.chat_type) + "</span>" +
            (c.unread_count > 0 ? ' <span class="pill" style="color:var(--accent);border-color:var(--accent-border)">' + c.unread_count + " unread</span>" : "") +
            "</div>" +
            '<div>#' + esc(c.chat_id) + " · " + fmtNum(c.message_count) + " msgs</div>" +
          "</div>" +
          '<div class="msg-text" style="color:var(--text-muted);font-size:12px">' + esc(c.last_message_preview || "") + "</div>" +
        "</div>"
      ).join("") + "</div>";
    }

    // search_contacts
    if (Array.isArray(r.contacts)) {
      if (!r.contacts.length) return '<div style="color:var(--text-muted);font-size:12.5px">No contacts returned.</div>';
      return '<div class="msg-feed">' + r.contacts.map((c) =>
        '<div class="msg-card">' +
          '<div class="msg-meta"><span class="msg-sender">' + esc(c.name) + '</span><span>' + esc(c.phone_number || c.jid) + "</span></div>" +
          '<div style="font-size:11.5px;color:var(--text-dim);font-family:var(--font-mono)">' + esc(c.jid) + (c.direct_chat_id ? " · chat_id=" + c.direct_chat_id : "") + "</div>" +
        "</div>"
      ).join("") + "</div>";
    }

    // get_chat_info / get_stats key-value summary
    const entries = Object.entries(r).filter(([, v]) => v !== null && v !== undefined && typeof v !== "object");
    return '<div class="kv-list">' + entries.map(([k, v]) =>
      '<div class="kv-k">' + esc(k) + '</div><div class="kv-v">' + esc(v) + "</div>"
    ).join("") + "</div>";
  }

  function renderEvents(data) {
    const events = data.events || [];
    const total = data.total || 0;
    document.getElementById("eventsCountPill").textContent =
      fmtNum(total) + (total === 1 ? " event" : " events");

    const listEl = document.getElementById("eventsList");
    if (!events.length) {
      listEl.innerHTML =
        '<div class="empty"><h3>No matching events</h3>' +
        '<p>Try widening the time window or clearing filters.</p></div>';
      document.getElementById("pager").style.display = "none";
      return;
    }

    listEl.innerHTML = events.map((ev) => {
      const isOpen = state.expandedIds.has(ev.id);
      const col = colorForAgent(ev.agent_id, ev.agent_name);
      const actCls = actionClass(ev.action, ev.kind);
      const isErr = ev.status !== "ok";
      const readableAvailable = hasReadableView(ev);
      const mode = state.viewModes.get(ev.id) || (readableAvailable ? "readable" : "json");

      const reqArgs = ev.request && typeof ev.request === "object" ? Object.entries(ev.request) : [];
      const reqTable = reqArgs.length
        ? '<div class="kv-list">' + reqArgs.map(([k, v]) =>
            '<div class="kv-k">' + esc(k) + '</div><div class="kv-v">' + esc(typeof v === "object" ? JSON.stringify(v) : v) + "</div>"
          ).join("") + "</div>"
        : '<div style="color:var(--text-dim);font-size:12px">No arguments (defaults used)</div>';

      const respBody = mode === "readable" && readableAvailable
        ? renderReadableResponse(ev)
        : '<pre class="json-view">' + highlightJson(ev.response) + "</pre>";

      const m = ev.agent_meta || {};
      const metaBits = [
        ["Agent ID", ev.agent_id],
        ["Identified via", sourceLabel(ev.agent_source)],
        m.oauth_client_name ? ["OAuth Client", m.oauth_client_name] : null,
        m.redirect_host ? ["Callback", m.redirect_host] : null,
        m.mcp_client_name ? ["MCP Client", m.mcp_client_name + (m.mcp_client_version ? " v" + m.mcp_client_version : "")] : null,
        m.transport ? ["Transport", m.transport] : null,
        m.remote_ip ? ["IP", m.remote_ip] : null,
        ["Payload", fmtBytes(ev.response_bytes)],
        ["UTC", ev.timestamp_iso],
        m.user_agent ? ["User-Agent", m.user_agent] : null,
      ].filter(Boolean).map(([k, v]) => "<span>" + esc(k) + ": <b>" + esc(v) + "</b></span>").join("");

      return (
        '<div class="ev-item' + (isOpen ? " open" : "") + '" data-ev-id="' + ev.id + '">' +
          '<div class="ev-row">' +
            '<div class="chev">▸</div>' +
            '<div class="col-time" title="' + esc(ev.timestamp_iso) + '">' +
              '<div class="time-rel">' + esc(fmtRel(ev.timestamp_iso)) + "</div>" +
              '<div class="time-abs">' + esc(fmtLocalTime(ev.timestamp_iso)) + "</div>" +
            "</div>" +
            '<div class="col-agent"><span class="agent-pill" title="' + esc(ev.agent_name + " (" + sourceLabel(ev.agent_source) + ")") + '">' +
              '<span class="agent-dot" style="background:' + col + '"></span>' + esc(ev.agent_name) +
            "</span></div>" +
            '<div class="col-action"><span class="action-badge ' + actCls + '" title="' + esc(ev.action) + '">' + esc(ev.action) + "</span></div>" +
            '<div class="col-asked" title="' + esc(ev.request_summary) + '">' + esc(ev.request_summary) + "</div>" +
            '<div class="col-got' + (isErr ? " err" : "") + '" title="' + esc(ev.response_summary) + '">' + esc(ev.response_summary) + "</div>" +
            '<div class="col-dur">' + ev.duration_ms + 'ms <span class="status-dot ' + (isErr ? "err" : "ok") + '"></span></div>' +
          "</div>" +
          '<div class="ev-detail">' +
            '<div class="detail-grid">' +
              '<div class="panel">' +
                '<div class="panel-head">' +
                  '<span>Asked (Request)</span>' +
                  '<div class="panel-tools"><button class="copy-btn" data-copy="req" data-id="' + ev.id + '">Copy JSON</button></div>' +
                "</div>" +
                '<div class="panel-body">' + reqTable + "</div>" +
              "</div>" +
              '<div class="panel">' +
                '<div class="panel-head">' +
                  '<span>Got Back (Response)</span>' +
                  '<div class="panel-tools">' +
                    (readableAvailable ? '<button class="tab-btn' + (mode === "readable" ? " active" : "") + '" data-mode="readable" data-id="' + ev.id + '">Readable</button>' : "") +
                    '<button class="tab-btn' + (mode === "json" ? " active" : "") + '" data-mode="json" data-id="' + ev.id + '">Raw JSON</button>' +
                    '<button class="copy-btn" data-copy="resp" data-id="' + ev.id + '">Copy</button>' +
                  "</div>" +
                "</div>" +
                '<div class="panel-body">' + respBody + "</div>" +
              "</div>" +
            "</div>" +
            '<div class="meta-strip">' + metaBits + "</div>" +
          "</div>" +
        "</div>"
      );
    }).join("");

    const evById = new Map(events.map((e) => [e.id, e]));

    listEl.querySelectorAll(".ev-item").forEach((item) => {
      const id = Number(item.getAttribute("data-ev-id"));
      item.querySelector(".ev-row").addEventListener("click", () => {
        if (state.expandedIds.has(id)) {
          state.expandedIds.delete(id);
          item.classList.remove("open");
        } else {
          state.expandedIds.add(id);
          item.classList.add("open");
        }
      });
    });

    listEl.querySelectorAll(".tab-btn[data-mode]").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        const id = Number(btn.getAttribute("data-id"));
        const mode = btn.getAttribute("data-mode");
        state.viewModes.set(id, mode);
        renderEvents(state.lastEvents);
      });
    });

    listEl.querySelectorAll(".copy-btn[data-copy]").forEach((btn) => {
      btn.addEventListener("click", async (e) => {
        e.stopPropagation();
        const id = Number(btn.getAttribute("data-id"));
        const which = btn.getAttribute("data-copy");
        const ev = evById.get(id);
        if (!ev) return;
        const payload = which === "req" ? ev.request : ev.response;
        try {
          await navigator.clipboard.writeText(JSON.stringify(payload, null, 2));
          const old = btn.textContent;
          btn.textContent = "Copied!";
          setTimeout(() => (btn.textContent = old), 1200);
        } catch (_err) {}
      });
    });

    // Pagination
    const pager = document.getElementById("pager");
    if (total > state.limit || state.offset > 0) {
      pager.style.display = "flex";
      const start = state.offset + 1;
      const end = Math.min(total, state.offset + events.length);
      document.getElementById("pagerInfo").textContent = "Showing " + start + "–" + end + " of " + fmtNum(total);
      document.getElementById("prevPageBtn").disabled = state.offset <= 0;
      document.getElementById("nextPageBtn").disabled = !data.has_more;
    } else {
      pager.style.display = "none";
    }
  }

  // Event bindings
  document.querySelectorAll("#rangeSeg button").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#rangeSeg button").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.hours = Number(btn.getAttribute("data-hours"));
      state.offset = 0;
      refreshAll();
    });
  });

  document.querySelectorAll("#statusSeg button").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#statusSeg button").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.status = btn.getAttribute("data-status") || "";
      state.offset = 0;
      refreshAll();
    });
  });

  document.getElementById("agentSelect").addEventListener("change", (e) => {
    state.agentId = e.target.value;
    state.offset = 0;
    refreshAll();
  });

  document.getElementById("clearAgentFilter").addEventListener("click", () => {
    state.agentId = "";
    state.offset = 0;
    refreshAll();
  });

  document.getElementById("actionSelect").addEventListener("change", (e) => {
    state.action = e.target.value;
    state.offset = 0;
    refreshAll();
  });

  const mediaOnlyBtn = document.getElementById("mediaOnlyBtn");
  mediaOnlyBtn.addEventListener("click", () => {
    state.mediaOnly = !state.mediaOnly;
    mediaOnlyBtn.classList.toggle("btn-live", state.mediaOnly);
    mediaOnlyBtn.classList.toggle("on", state.mediaOnly);
    state.offset = 0;
    refreshAll();
  });

  // Media gallery scope toggle + All Media browser + Delete/Revoke modals
  document.querySelectorAll("#mediaScopeSeg button").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#mediaScopeSeg button").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.mediaScope = btn.getAttribute("data-scope") || "window";
      refreshAll();
    });
  });

  document.getElementById("openAllMediaBtn").addEventListener("click", openAllMediaModal);
  document.getElementById("mediaShowAllInlineBtn").addEventListener("click", openAllMediaModal);
  document.getElementById("closeAllMediaBtn").addEventListener("click", closeAllMediaModal);
  document.getElementById("allMediaModal").addEventListener("click", (e) => {
    if (e.target.id === "allMediaModal") closeAllMediaModal();
  });
  document.getElementById("allMediaLoadMoreBtn").addEventListener("click", () => {
    fetchAllMediaPage({ reset: false });
  });

  let allMediaDebounce = null;
  const allMediaSearch = document.getElementById("allMediaSearch");
  const allMediaSearchClear = document.getElementById("allMediaSearchClear");
  allMediaSearch.addEventListener("input", () => {
    state.allMediaQuery = allMediaSearch.value;
    allMediaSearchClear.classList.toggle("show", Boolean(state.allMediaQuery));
    clearTimeout(allMediaDebounce);
    allMediaDebounce = setTimeout(() => fetchAllMediaPage({ reset: true }), 200);
  });
  allMediaSearchClear.addEventListener("click", () => {
    allMediaSearch.value = "";
    state.allMediaQuery = "";
    allMediaSearchClear.classList.remove("show");
    fetchAllMediaPage({ reset: true });
  });

  document.querySelectorAll("#allMediaTypeSeg button").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#allMediaTypeSeg button").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.allMediaType = btn.getAttribute("data-mtype") || "";
      fetchAllMediaPage({ reset: true });
    });
  });

  document.getElementById("revokedPillBtn").addEventListener("click", openRevokedModal);
  document.getElementById("closeRevokedBtn").addEventListener("click", closeRevokedModal);
  document.getElementById("revokedModal").addEventListener("click", (e) => {
    if (e.target.id === "revokedModal") closeRevokedModal();
  });

  document.getElementById("toastUndoBtn").addEventListener("click", async () => {
    const ref = state.lastRevokedPayload;
    if (!ref) return;
    if (await unrevokeMedia(ref)) {
      showToast("Media link restored");
      await refreshAll();
    }
  });

  let searchDebounce = null;
  const searchInput = document.getElementById("searchInput");
  const searchClear = document.getElementById("searchClear");
  searchInput.addEventListener("input", () => {
    state.query = searchInput.value;
    searchClear.classList.toggle("show", Boolean(state.query));
    clearTimeout(searchDebounce);
    searchDebounce = setTimeout(() => {
      state.offset = 0;
      refreshAll();
    }, 220);
  });
  searchClear.addEventListener("click", () => {
    searchInput.value = "";
    state.query = "";
    searchClear.classList.remove("show");
    state.offset = 0;
    refreshAll();
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      if (document.getElementById("revokedModal").classList.contains("open")) {
        closeRevokedModal();
        return;
      }
      if (state.allMediaOpen) {
        closeAllMediaModal();
        return;
      }
    }
    if (e.key === "/" && document.activeElement !== searchInput && !["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement.tagName)) {
      e.preventDefault();
      searchInput.focus();
    }
  });

  document.getElementById("prevPageBtn").addEventListener("click", () => {
    state.offset = Math.max(0, state.offset - state.limit);
    refreshAll();
  });
  document.getElementById("nextPageBtn").addEventListener("click", () => {
    state.offset += state.limit;
    refreshAll();
  });

  document.getElementById("refreshBtn").addEventListener("click", refreshAll);

  const liveBtn = document.getElementById("liveBtn");
  function syncLiveTimer() {
    if (state.timer) clearInterval(state.timer);
    state.timer = state.live ? setInterval(refreshAll, 5000) : null;
    liveBtn.classList.toggle("on", state.live);
  }
  liveBtn.addEventListener("click", () => {
    state.live = !state.live;
    syncLiveTimer();
    if (state.live) refreshAll();
  });

  document.getElementById("exportBtn").addEventListener("click", () => {
    const q = state.hours > 0 ? "?hours=" + encodeURIComponent(state.hours) : "";
    window.location.href = "/api/logs/export" + q;
  });

  document.getElementById("clearBtn").addEventListener("click", async () => {
    if (!confirm("Clear all recorded activity log entries? This cannot be undone.")) return;
    const res = await fetch("/api/logs/clear", {
      method: "POST",
      credentials: "same-origin",
      headers: { "X-Requested-With": "whatsapp-mcp-viewer" },
    });
    if (res.ok) {
      state.offset = 0;
      state.expandedIds.clear();
      refreshAll();
    }
  });

  // Light / Dark theme toggle
  const themeBtn = document.getElementById("themeBtn");
  function applyTheme(t) {
    document.documentElement.setAttribute("data-theme", t);
    themeBtn.textContent = t === "dark" ? "Light" : "Dark";
    try { localStorage.setItem("wa_mcp_theme", t); } catch (_e) {}
  }
  const savedTheme = (() => { try { return localStorage.getItem("wa_mcp_theme"); } catch (_e) { return null; } })();
  applyTheme(savedTheme === "light" ? "light" : "dark");
  themeBtn.addEventListener("click", () => {
    const cur = document.documentElement.getAttribute("data-theme");
    applyTheme(cur === "dark" ? "light" : "dark");
  });

  syncLiveTimer();
  refreshAll();
})();
