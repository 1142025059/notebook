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

// ---------- 聊天上下文用量指示 ----------
// 聊天页底部的圆环 + 「已用 / 窗口容量 · 百分比」。用量来自上游模型返回的
// usage（prompt + completion），窗口容量在 AI 配置页按能力填写；未填写时
// 只显示已用 token 数。三处聊天模板共用：页面加载时按 data-* 初始渲染，
// 每轮回答结束（SSE done 事件）时调用 nbCtxUpdate 实时刷新。
(function () {
  function fmtTokens(n) {
    if (n >= 1000000) return (n / 1000000).toFixed(1) + 'M';
    if (n >= 1000) return (n / 1000).toFixed(1) + 'k';
    return String(n);
  }

  function paint(el, usage, windowSize) {
    var ring = el.querySelector('.ctx-ring');
    var text = el.querySelector('.ctx-usage-text');
    if (!ring || !text) return;
    var used = usage ? (usage.prompt_tokens || 0) + (usage.completion_tokens || 0) : 0;
    el.title = usage
      ? '上次请求的真实用量：prompt ' + (usage.prompt_tokens || 0) +
        ' + 回复 ' + (usage.completion_tokens || 0) + ' = ' + used +
        ' tokens（接口返回，不是字符数 × 估算系数）'
      : '还没有完成的请求，暂无用量数据';
    if (!usage) {
      text.textContent = '上下文 —（还没有用量数据）';
      ring.style.setProperty('--p', '0%');
      ring.classList.remove('warn', 'bad');
      return;
    }
    if (windowSize > 0) {
      var pct = Math.min(100, used * 100 / windowSize);
      text.textContent = '上下文 ' + fmtTokens(used) + ' / ' + fmtTokens(windowSize) +
        ' tokens · ' + pct.toFixed(1) + '%';
      ring.style.setProperty('--p', pct.toFixed(2) + '%');
      ring.classList.toggle('warn', pct >= 70 && pct < 90);
      ring.classList.toggle('bad', pct >= 90);
    } else {
      text.textContent = '上下文 ' + fmtTokens(used) + ' tokens（窗口容量未设置，可在 AI 配置页填写）';
      ring.style.setProperty('--p', '0%');
      ring.classList.remove('warn', 'bad');
    }
  }

  window.nbCtxInit = function (el) {
    if (!el) return;
    var usage = el.dataset.has === '1' ? {
      prompt_tokens: parseInt(el.dataset.prompt || '0', 10) || 0,
      completion_tokens: parseInt(el.dataset.completion || '0', 10) || 0
    } : null;
    var windowSize = parseInt(el.dataset.window || '0', 10) || 0;
    el.innerHTML = '<span class="ctx-ring" aria-hidden="true"></span>' +
                   '<span class="ctx-usage-text"></span>';
    paint(el, usage, windowSize);
    el.nbSetUsage = function (next) { paint(el, next, windowSize); };
  };

  window.nbCtxUpdate = function (usage) {
    var el = document.getElementById('ctx-usage');
    if (el && el.nbSetUsage) el.nbSetUsage(usage);
  };
})();
