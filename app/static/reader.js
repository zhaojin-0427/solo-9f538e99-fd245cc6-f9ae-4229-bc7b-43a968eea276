/* Reader page: outline visible word boxes and support #word=<index>
 * deep links coming from search results.
 */
(function () {
  "use strict";

  const stage = document.getElementById("stage");
  const canvas = document.getElementById("overlay");
  const ctx = canvas.getContext("2d");
  const img = document.getElementById("page-image");
  const textEl = document.getElementById("visible-text");
  const words = JSON.parse(textEl.dataset.words);
  const imgWidth = Number(stage.dataset.width);
  const imgHeight = Number(stage.dataset.height);

  function draw(highlightIndex) {
    canvas.width = imgWidth;
    canvas.height = imgHeight;
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    for (const w of words) {
      if (w.word_index === highlightIndex) {
        ctx.lineWidth = 3;
        ctx.strokeStyle = "rgba(29, 78, 216, 0.95)";
        ctx.fillStyle = "rgba(29, 78, 216, 0.12)";
        ctx.fillRect(w.x, w.y, w.w, w.h);
        ctx.strokeRect(w.x, w.y, w.w, w.h);
      }
    }
  }

  function highlightFromHash() {
    const match = window.location.hash.match(/word=(\d+)/);
    draw(match ? Number(match[1]) : -1);
  }

  img.addEventListener("load", highlightFromHash);
  window.addEventListener("resize", highlightFromHash);
  if (img.complete) highlightFromHash();
  window.addEventListener("hashchange", highlightFromHash);
})();
