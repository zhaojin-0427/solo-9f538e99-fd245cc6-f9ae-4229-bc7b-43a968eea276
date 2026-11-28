/* Librarian redaction tool: draw mask rectangles on the original page image.
 * All coordinates are stored in *image pixels*; the canvas is only a scaled
 * view, so redactions stay correct regardless of display size.
 */
(function () {
  "use strict";

  const stage = document.getElementById("stage");
  const canvas = document.getElementById("overlay");
  const ctx = canvas.getContext("2d");
  const img = document.getElementById("page-image");
  const pageId = Number(stage.dataset.pageId);
  const imgWidth = Number(stage.dataset.width);
  const imgHeight = Number(stage.dataset.height);
  const wordList = document.getElementById("word-list");
  const maskCountEl = document.getElementById("mask-count");

  let words = [];
  let masks = [];
  let drag = null; // {startX, startY, currentX, currentY} in image pixels

  function toImageCoords(evt) {
    const rect = img.getBoundingClientRect();
    const scaleX = imgWidth / rect.width;
    const scaleY = imgHeight / rect.height;
    return {
      x: Math.round((evt.clientX - rect.left) * scaleX),
      y: Math.round((evt.clientY - rect.top) * scaleY),
    };
  }

  function clamp(point) {
    return {
      x: Math.min(Math.max(point.x, 0), imgWidth - 1),
      y: Math.min(Math.max(point.y, 0), imgHeight - 1),
    };
  }

  function normalizeBox(a, b) {
    const x = Math.max(0, Math.min(a.x, b.x));
    const y = Math.max(0, Math.min(a.y, b.y));
    const x2 = Math.min(imgWidth, Math.max(a.x, b.x) + 1);
    const y2 = Math.min(imgHeight, Math.max(a.y, b.y) + 1);
    return { x, y, w: x2 - x, h: y2 - y };
  }

  function intersects(a, b) {
    return !(
      a.x + a.w <= b.x ||
      b.x + b.w <= a.x ||
      a.y + a.h <= b.y ||
      b.y + b.h <= a.y
    );
  }

  function resizeCanvas() {
    // Backing store keeps image resolution; CSS scales it to the displayed img.
    canvas.width = imgWidth;
    canvas.height = imgHeight;
    draw();
  }

  function draw() {
    ctx.clearRect(0, 0, canvas.width, canvas.height);

    // Existing accepted masks: solid black like the rendered output.
    ctx.fillStyle = "rgba(0, 0, 0, 0.92)";
    for (const m of masks) {
      ctx.fillRect(m.x, m.y, m.w, m.h);
    }

    // In-progress rectangle: translucent red so the underlying text stays
    // visible while drawing.
    if (drag) {
      const box = normalizeBox(drag.start, drag.current);
      ctx.fillStyle = "rgba(220, 38, 38, 0.45)";
      ctx.strokeStyle = "rgba(220, 38, 38, 0.95)";
      ctx.lineWidth = 2;
      ctx.fillRect(box.x, box.y, box.w, box.h);
      ctx.strokeRect(box.x, box.y, box.w, box.h);
    }
    renderWordList();
  }

  function renderWordList() {
    const previewMask = drag ? masks.concat([normalizeBox(drag.start, drag.current)]) : masks;
    wordList.innerHTML = "";
    for (const w of words) {
      const span = document.createElement("span");
      span.className = "word";
      const covered = previewMask.some((m) => intersects(m, w.box));
      if (covered || !w.visible) {
        span.classList.add("hidden-word");
        span.title = "已被遮挡，整词从页内文字与搜索中移除";
      }
      span.textContent = w.text;
      wordList.appendChild(span);
    }
  }

  stage.addEventListener("mousedown", (evt) => {
    if (evt.button !== 0) return;
    drag = { start: clamp(toImageCoords(evt)), current: clamp(toImageCoords(evt)) };
    draw();
    evt.preventDefault();
  });

  window.addEventListener("mousemove", (evt) => {
    if (!drag) return;
    drag.current = clamp(toImageCoords(evt));
    draw();
  });

  window.addEventListener("mouseup", async (evt) => {
    if (!drag) return;
    const box = normalizeBox(drag.start, drag.current);
    drag = null;
    if (box.w < 2 || box.h < 2) {
      draw(); // treat as a click, no mask
      return;
    }
    try {
      const resp = await fetch(
        `/librarian/api/pages/${pageId}/masks`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(box),
        }
      );
      const payload = await resp.json();
      if (!resp.ok) {
        alert("遮挡被拒绝：" + (payload.error || resp.status));
        draw();
        return;
      }
      masks.push({ id: payload.mask_id, ...box });
      maskCountEl.textContent = String(masks.length);
      if (payload.status !== "draft") {
        // Supplemental mask: the page is withdrawn until the new render
        // finishes. Prompt the librarian to refresh for the new status.
        flashNotice("补遮已受理，本页已立即撤下并重新排队出图。");
      }
      draw();
    } catch (err) {
      alert("提交遮挡失败：" + err);
      draw();
    }
  });

  function flashNotice(text) {
    let bar = document.querySelector(".live-notice");
    if (!bar) {
      bar = document.createElement("div");
      bar.className = "flash flash-ok live-notice";
      document.querySelector(".review-toolbar").after(bar);
    }
    bar.textContent = text;
  }

  async function load() {
    const resp = await fetch(`/librarian/api/pages/${pageId}/words`);
    if (!resp.ok) {
      wordList.textContent = "加载词框失败";
      return;
    }
    const data = await resp.json();
    words = data.words;
    masks = data.masks;
    maskCountEl.textContent = String(masks.length);
    resizeCanvas();
  }

  img.addEventListener("load", resizeCanvas);
  window.addEventListener("resize", resizeCanvas);
  if (img.complete) resizeCanvas();
  load();

  // Poll status while the page is queued/rendering so the toolbar reflects
  // publication without a manual refresh.
  const poll = setInterval(async () => {
    try {
      const resp = await fetch(`/librarian/api/pages/${pageId}/words`);
      if (!resp.ok) return;
      const data = await resp.json();
      const statusEl = document.querySelector(".status");
      if (statusEl && statusEl.textContent !== data.page.status) {
        window.location.reload();
      }
      if (data.page.status === "published" || data.page.status === "failed") {
        clearInterval(poll);
      }
    } catch (_) { /* transient: keep polling */ }
  }, 2000);
})();
