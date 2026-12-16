(function () {
  function flash(btn) {
    var previous = btn.textContent;
    btn.textContent = "Copied";
    btn.classList.add("copied");
    window.setTimeout(function () {
      btn.textContent = previous;
      btn.classList.remove("copied");
    }, 1200);
  }

  function copyText(text, btn) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(function () {
        flash(btn);
      }).catch(function () {
        fallbackCopy(text, btn);
      });
      return;
    }
    fallbackCopy(text, btn);
  }

  function fallbackCopy(text, btn) {
    var ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.left = "-9999px";
    document.body.appendChild(ta);
    ta.select();
    try {
      document.execCommand("copy");
      flash(btn);
    } catch (_err) {
      /* ignore */
    }
    document.body.removeChild(ta);
  }

  document.querySelectorAll(".copy-btn").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var text = btn.getAttribute("data-copy") || "";
      if (text) copyText(text, btn);
    });
  });

  document.querySelectorAll(".refresh-btn").forEach(function (btn) {
    btn.addEventListener("click", function () {
      window.location.reload();
    });
  });
})();
