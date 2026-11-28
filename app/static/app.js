// 给带 data-md 的 textarea 搭建「左源码 / 右实时预览」分屏（参考 notebox 的实现）：
// 左栏是原生 textarea 本身（不套编辑器库），右栏用和最终展示完全相同的渲染引擎
// （/markdown/preview → render_md）出 HTML，预览即保存后的效果，无防抖等待感。
// 原 textarea 移入左栏，name 不变，表单提交逻辑不受影响。
(function () {
  var TOOLBAR = [
    ['H1', 'title', '# ', ''],
    ['H2', 'title', '## ', ''],
    ['H3', 'title', '### ', ''],
    ['B', 'bold', '**', '**'],
    ['I', 'italic', '*', '*'],
    ['S', 'strike', '~~', '~~'],
    ['`', 'code', '`', '`'],
    ['引用', 'quote', '> ', ''],
    ['• 列表', 'list', '- ', ''],
    ['1. 列表', 'olist', '1. ', ''],
    ['☐ 任务', 'check', '- [ ] ', ''],
    ['代码块', 'fence', '```\n', '\n```'],
    ['表格', 'table', '', ''],
    ['全屏', 'fullscreen', '', '']
  ];

  var TABLE_SNIPPET = '| 列1 | 列2 |\n| --- | --- |\n| 内容 | 内容 |';

  // 清理「只有井号的空标题行」：删光标题文字后的残留，没有意义还会污染保存内容
  function cleanMarkdown(text) {
    return text.replace(/^#{1,6}[ \t]*(?:\n|$)/gm, '');
  }

  function buildToolbar(split, ta, pane) {
    var bar = document.createElement('div');
    bar.className = 'md-toolbar';
    TOOLBAR.forEach(function (item) {
      var btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'md-toolbar-btn' + (item[1] === 'fullscreen' ? ' push-right' : '');
      btn.textContent = item[0];
      btn.addEventListener('click', function () {
        if (item[1] === 'fullscreen') {
          split.classList.toggle('md-fullscreen');
          return;
        }
        var start = ta.selectionStart;
        var end = ta.selectionEnd;
        var selected = ta.value.slice(start, end);
        var insert;
        if (item[1] === 'table') {
          insert = (ta.value.slice(0, start) ? '\n\n' : '') + TABLE_SNIPPET + '\n';
          ta.setRangeText(insert, start, end, 'end');
        } else {
          // 行前缀类（标题/引用/列表）作用在光标所在行，包裹类作用在选区
          var lineStart = ta.value.lastIndexOf('\n', start - 1) + 1;
          if (item[2] && !item[3]) {
            ta.setRangeText(item[2], lineStart, lineStart, 'preserve');
            var after = item[2].length;
            ta.setSelectionRange(start + after, end + after);
          } else {
            ta.setRangeText(item[2] + selected + item[3], start, end, 'end');
            var head = item[2].length;
            ta.setSelectionRange(start + head, start + head + selected.length);
          }
        }
        ta.focus();
        ta.dispatchEvent(new Event('input', { bubbles: true }));
      });
      bar.appendChild(btn);
    });
    return bar;
  }

  document.querySelectorAll('textarea[data-md]').forEach(function (ta) {
    var height = Math.max(parseInt(ta.getAttribute('rows'), 10) || 10, 5) * 34 + 180;

    var split = document.createElement('div');
    split.className = 'md-split';
    split.style.height = height + 'px';
    ta.insertAdjacentElement('afterend', split);

    var bar = buildToolbar(split, ta);
    split.appendChild(bar);

    var wrap = document.createElement('div');
    wrap.className = 'md-panes';
    split.appendChild(wrap);
    wrap.appendChild(ta);
    ta.classList.add('md-src');

    var pane = document.createElement('div');
    pane.className = 'md-preview';
    var body = document.createElement('div');
    body.className = 'md md-preview-body';
    pane.appendChild(body);
    wrap.appendChild(pane);

    var timer = null;
    var lastSent = null;

    function renderNow() {
      var text = ta.value;
      if (text === lastSent) return;
      lastSent = text;
      if (!text.trim()) {
        body.innerHTML = '<p class="md-preview-empty">这里会实时显示 Markdown 效果</p>';
        return;
      }
      fetch('/markdown/preview', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text: text })
      })
        .then(function (res) { return res.json(); })
        .then(function (data) { body.innerHTML = data.html; })
        .catch(function () { /* 本地服务不可达时保留上一次预览 */ });
    }

    ta.addEventListener('input', function () {
      clearTimeout(timer);
      timer = setTimeout(renderNow, 100);
    });

    // 左栏滚动时右栏按比例跟随，长内容不用两边各自拖
    ta.addEventListener('scroll', function () {
      var max = ta.scrollHeight - ta.clientHeight;
      var ratio = max > 0 ? ta.scrollTop / max : 0;
      pane.scrollTop = ratio * (pane.scrollHeight - pane.clientHeight);
    });

    // 提交前清理空标题行（与原编辑器行为一致）
    var form = ta.closest('form');
    if (form) {
      form.addEventListener('submit', function () {
        ta.value = cleanMarkdown(ta.value);
      }, true);
    }

    renderNow();
  });
})();
