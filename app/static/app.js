// Markdown 编辑框：给带 data-md 的 textarea 插入「预览」切换按钮，
// 预览由服务端 /api/preview 渲染，和最终展示效果完全一致。
(function () {
  document.querySelectorAll('textarea[data-md]').forEach(function (ta) {
    var toolbar = document.createElement('div');
    toolbar.className = 'md-toolbar';
    var btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'btn small md-toggle';
    btn.textContent = '预览';
    toolbar.appendChild(btn);

    var panel = document.createElement('div');
    panel.className = 'md md-preview';
    panel.hidden = true;

    ta.insertAdjacentElement('beforebegin', toolbar);
    ta.insertAdjacentElement('afterend', panel);

    var timer = null;
    function render() {
      fetch('/api/preview', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text: ta.value })
      })
        .then(function (r) { return r.json(); })
        .then(function (d) { panel.innerHTML = d.html; });
    }

    btn.addEventListener('click', function () {
      panel.hidden = !panel.hidden;
      btn.textContent = panel.hidden ? '预览' : '收起预览';
      if (!panel.hidden) render();
    });

    ta.addEventListener('input', function () {
      if (panel.hidden) return;
      clearTimeout(timer);
      timer = setTimeout(render, 250);
    });
  });
})();
