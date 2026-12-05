// 图库图片预览：全屏、滚轮缩放、拖动、双击放大、触摸双指缩放。
(function () {
  var box = document.getElementById('image-lightbox');
  if (!box) return;
  var stage = box.querySelector('.lightbox-stage');
  var img = box.querySelector('.lightbox-img');
  var title = box.querySelector('.lightbox-title');
  var detail = box.querySelector('.lightbox-detail');
  var closeBtn = box.querySelector('[data-lightbox-close]');
  var zoomIn = box.querySelector('[data-lightbox-zoom-in]');
  var zoomOut = box.querySelector('[data-lightbox-zoom-out]');
  var resetBtn = box.querySelector('[data-lightbox-reset]');

  var MAX_SCALE = 8;
  var scale = 1;
  var tx = 0;
  var ty = 0;
  var currentTrigger = null;
  var pointers = {};
  var pointerCount = 0;
  var dragging = false;
  var moved = false;
  var dragStart = null;
  var pinchStart = null;

  function clamp(v, lo, hi) { return Math.min(hi, Math.max(lo, v)); }
  function dist(a, b) { return Math.hypot(a.x - b.x, a.y - b.y); }

  function apply() {
    img.style.transform = 'translate(' + tx + 'px,' + ty + 'px) scale(' + scale + ')';
  }

  function clampPan() {
    var maxX = Math.max(0, (img.clientWidth * scale - stage.clientWidth) / 2);
    var maxY = Math.max(0, (img.clientHeight * scale - stage.clientHeight) / 2);
    tx = clamp(tx, -maxX, maxX);
    ty = clamp(ty, -maxY, maxY);
  }

  function reset() {
    scale = 1;
    tx = 0;
    ty = 0;
    apply();
  }

  function zoomAt(clientX, clientY, factor) {
    var next = clamp(scale * factor, 1, MAX_SCALE);
    if (Math.abs(next - scale) < 0.001) return;
    var rect = stage.getBoundingClientRect();
    var cx = clientX - (rect.left + rect.width / 2);
    var cy = clientY - (rect.top + rect.height / 2);
    var ratio = next / scale;
    tx = cx - (cx - tx) * ratio;
    ty = cy - (cy - ty) * ratio;
    scale = next;
    clampPan();
    apply();
  }

  function zoomCenter(factor) {
    var rect = stage.getBoundingClientRect();
    zoomAt(rect.left + rect.width / 2, rect.top + rect.height / 2, factor);
  }

  function open(trigger) {
    currentTrigger = trigger;
    var src = trigger.getAttribute('data-full') || trigger.getAttribute('src');
    if (!src) return;
    img.src = src;
    var text = trigger.getAttribute('data-title') || trigger.getAttribute('alt') || '';
    if (title) title.textContent = text;
    img.alt = text;

    var href = trigger.getAttribute('data-detail');
    if (detail) {
      if (href) {
        detail.href = href;
        detail.hidden = false;
      } else {
        detail.hidden = true;
        detail.removeAttribute('href');
      }
    }

    box.hidden = false;
    document.body.classList.add('lightbox-open');
    reset();
    if (closeBtn) closeBtn.focus();
  }

  function close() {
    box.hidden = true;
    document.body.classList.remove('lightbox-open');
    img.removeAttribute('src');
    pointers = {};
    pointerCount = 0;
    dragging = false;
    dragStart = null;
    pinchStart = null;
    stage.classList.remove('dragging');
    if (currentTrigger && currentTrigger.focus) currentTrigger.focus();
    currentTrigger = null;
  }

  // 触发源：显式标了 data-lightbox 的元素（图库缩略图等），以及正文里的图片
  // （知识总结 / 题目 / AI 回答 / 编辑器预览）。正文图用事件委托而不是逐个打标记，
  // 流式输出的回答也能点开；包在链接里的图不拦截，仍然走链接。
  function findTrigger(e) {
    if (!e.target || !e.target.closest) return null;
    var marked = e.target.closest('[data-lightbox]');
    if (marked) return marked;
    var img = e.target.closest('.md img, .md-bubble img, .md-preview-body img');
    if (!img || !img.getAttribute('src')) return null;
    if (img.closest('a')) return null;
    if (img.closest('#image-lightbox')) return null;
    return img;
  }

  document.addEventListener('click', function (e) {
    var trigger = findTrigger(e);
    if (!trigger) return;
    if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    e.preventDefault();
    open(trigger);
  });

  if (closeBtn) closeBtn.addEventListener('click', close);
  if (zoomIn) zoomIn.addEventListener('click', function () { zoomCenter(1.4); });
  if (zoomOut) zoomOut.addEventListener('click', function () { zoomCenter(1 / 1.4); });
  if (resetBtn) resetBtn.addEventListener('click', reset);
  if (img) img.addEventListener('load', reset);

  box.addEventListener('click', function (e) {
    if (e.target === box) close();
  });

  stage.addEventListener('wheel', function (e) {
    e.preventDefault();
    zoomAt(e.clientX, e.clientY, Math.exp(-e.deltaY * 0.0015));
  }, { passive: false });

  stage.addEventListener('dblclick', function (e) {
    e.preventDefault();
    if (scale > 1.01) reset();
    else zoomAt(e.clientX, e.clientY, 2.5);
  });

  stage.addEventListener('pointerdown', function (e) {
    if (e.pointerType === 'mouse' && e.button !== 0) return;
    pointers[e.pointerId] = { x: e.clientX, y: e.clientY };
    pointerCount++;
    if (stage.setPointerCapture) {
      try { stage.setPointerCapture(e.pointerId); } catch (err) {}
    }
    if (pointerCount === 1) {
      dragging = true;
      moved = false;
      dragStart = { x: e.clientX, y: e.clientY, tx: tx, ty: ty };
      stage.classList.add('dragging');
    } else if (pointerCount === 2) {
      dragging = false;
      moved = true;
      stage.classList.remove('dragging');
      var pts = Object.keys(pointers).map(function (k) { return pointers[k]; });
      pinchStart = {
        dist: dist(pts[0], pts[1]),
        scale: scale,
        tx: tx,
        ty: ty,
        midX: (pts[0].x + pts[1].x) / 2,
        midY: (pts[0].y + pts[1].y) / 2
      };
    }
  });

  stage.addEventListener('pointermove', function (e) {
    if (!pointers[e.pointerId]) return;
    pointers[e.pointerId] = { x: e.clientX, y: e.clientY };

    if (pointerCount === 2 && pinchStart) {
      var pts = Object.keys(pointers).map(function (k) { return pointers[k]; });
      var d = dist(pts[0], pts[1]);
      var next = clamp(pinchStart.scale * (d / pinchStart.dist), 1, MAX_SCALE);
      var rect = stage.getBoundingClientRect();
      var midX = (pts[0].x + pts[1].x) / 2 - (rect.left + rect.width / 2);
      var midY = (pts[0].y + pts[1].y) / 2 - (rect.top + rect.height / 2);
      var startMidX = pinchStart.midX - (rect.left + rect.width / 2);
      var startMidY = pinchStart.midY - (rect.top + rect.height / 2);
      var ratio = next / pinchStart.scale;
      scale = next;
      tx = midX - (startMidX - pinchStart.tx) * ratio;
      ty = midY - (startMidY - pinchStart.ty) * ratio;
      clampPan();
      apply();
      e.preventDefault();
      return;
    }

    if (!dragging || !dragStart) return;
    var dx = e.clientX - dragStart.x;
    var dy = e.clientY - dragStart.y;
    if (Math.abs(dx) + Math.abs(dy) > 3) moved = true;
    if (scale > 1) {
      tx = dragStart.tx + dx;
      ty = dragStart.ty + dy;
      clampPan();
      apply();
    }
    e.preventDefault();
  });

  function release(e) {
    if (pointers[e.pointerId]) {
      delete pointers[e.pointerId];
      pointerCount = Math.max(0, pointerCount - 1);
    }
    if (pointerCount < 2) pinchStart = null;
    if (pointerCount === 0) {
      dragging = false;
      dragStart = null;
      stage.classList.remove('dragging');
    }
  }
  stage.addEventListener('pointerup', release);
  stage.addEventListener('pointercancel', release);

  stage.addEventListener('click', function (e) {
    if (e.target === stage && !moved) close();
  });

  document.addEventListener('keydown', function (e) {
    if (!box.hidden && e.key === 'Escape') close();
  });
})();