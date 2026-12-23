// Both viewers use captured text blocks. Never reconstruct old responses from JSON.
window.mountResponse = function mountResponse(container, options) {
  "use strict";
  const { readable, texts, source, note, initial, onChange } = options;
  const toolbar = options.toolbar || container;
  const hasText = Array.isArray(texts) && texts.length > 0;
  const make = (tag, cls, text) => {
    const n = document.createElement(tag);
    n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  };
  function panel(title, value) {
    const section = make("section", "wire-panel");
    const heading = make("div", "wire-heading");
    heading.appendChild(make("strong", "", title));
    const copy = make("button", "wire-copy", "Copy");
    copy.type = "button";
    copy.setAttribute("aria-label", "Copy " + title);
    copy.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(value);
        copy.textContent = "Copied";
      } catch (_) {
        copy.textContent = "Copy failed";
      }
      setTimeout(() => { copy.textContent = "Copy"; }, 1500);
    });
    heading.appendChild(copy);
    section.append(heading, make("pre", "wire-value", value));
    return section;
  }
  const tabs = make("div", "wire-tabs");
  tabs.setAttribute("role", "group");
  tabs.setAttribute("aria-label", "Response view");
  const panes = make("div", "wire-panes");
  const choices = [];
  if (readable) choices.push(["readable", "Readable"]);
  if (hasText) choices.push(["text", "Agent text"]);
  choices.push(["json", "Source JSON"]);
  if (hasText) choices.push(["compare", "Compare"]);
  let json;
  function select(mode) {
    tabs.querySelectorAll("button").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.mode === mode)));
    if (readable) readable.hidden = mode !== "readable";
    panes.hidden = mode === "readable";
    panes.replaceChildren();
    panes.classList.toggle("compare", mode === "compare");
    if (mode === "text" || mode === "compare") {
      const group = make("div", "wire-blocks");
      texts.forEach((text, i) => {
        const suffix = texts.length === 1 ? "" : " · block " + (i + 1) + " of " + texts.length;
        group.appendChild(panel("Agent text" + suffix, text));
      });
      panes.appendChild(group);
    }
    if (mode === "json" || mode === "compare") {
      json ??= JSON.stringify(source, null, 2);
      panes.appendChild(panel("Source JSON", json));
    }
    if (onChange) onChange(mode);
  }
  for (const [mode, label] of choices) {
    const b = make("button", "wire-tab", label);
    b.type = "button";
    b.dataset.mode = mode;
    b.addEventListener("click", () => select(mode));
    tabs.appendChild(b);
  }
  if (note) tabs.appendChild(make("span", "wire-note", note));
  toolbar.replaceChildren(tabs);
  if (toolbar !== container) container.replaceChildren();
  container.appendChild(panes);
  select(choices.some(([key]) => key === initial) ? initial : choices[0][0]);
};
