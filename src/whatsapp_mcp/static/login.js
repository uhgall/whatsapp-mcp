(function () {
  var params = new URLSearchParams(window.location.search);
  var next = params.get("next");
  if (next && next.charAt(0) === "/" && next.indexOf("//") === -1) {
    document.getElementById("next").value = next;
  }
})();
