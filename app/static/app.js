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

// ---------- 聊天输入框：多行输入 + 发送 / 停止按钮 ----------
// 三处聊天页共用：textarea 随内容自动增高（最多约 6 行）；Enter 发送、
// Shift+Enter 换行，中文输入法选词中的 Enter 不发送；流式回复期间按钮
// 变成灰色的「停止」，点击后由页面回调中止本轮。
(function () {
  var MAX_HEIGHT = 132;

  window.nbChatInput = function (form, input, btn, onStop) {
    var busy = false;
    var composing = false;

    function autosize() {
      input.style.height = 'auto';
      var height = Math.min(input.scrollHeight, MAX_HEIGHT);
      input.style.height = height + 'px';
      input.style.overflowY = input.scrollHeight > MAX_HEIGHT ? 'auto' : 'hidden';
    }

    input.addEventListener('compositionstart', function () { composing = true; });
    input.addEventListener('compositionend', function () { composing = false; });
    input.addEventListener('input', autosize);
    input.addEventListener('keydown', function (e) {
      if (e.key !== 'Enter' || e.shiftKey || e.ctrlKey || e.altKey || e.metaKey) return;
      if (composing || e.isComposing || e.keyCode === 229) return;   // 输入法选词中
      if (busy) return;                        // 生成中 Enter 只换行，不发送
      e.preventDefault();
      if (form.requestSubmit) form.requestSubmit();
      else form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    });

    btn.addEventListener('click', function (e) {
      if (!busy) return;                       // 空闲时交给表单默认提交
      e.preventDefault();
      if (onStop) onStop();
    });

    function setBusy(next) {
      busy = !!next;
      btn.textContent = busy ? '停止' : '发送';
      btn.classList.toggle('stop', busy);
      btn.classList.toggle('primary', !busy);
      btn.type = busy ? 'button' : 'submit';
      btn.title = busy ? '停止生成' : '发送（Enter），换行（Shift+Enter）';
    }

    setBusy(false);
    autosize();
    return { busy: function () { return busy; }, setBusy: setBusy, autosize: autosize };
  };

  // 通知服务端撤销本轮（删掉已落库的用户消息）；请求失败也不阻塞界面上的停止。
  window.nbChatStop = function (url, turnId) {
    if (!turnId) return;
    try {
      fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ turn_id: turnId }),
        keepalive: true
      }).catch(function () {});
    } catch (_) { /* 不支持 keepalive 的浏览器忽略 */ }
  };

  // 每轮一个唯一 id：停止接口按它找到服务端正在跑的那一轮
  window.nbTurnId = function () {
    if (window.crypto && crypto.randomUUID) return crypto.randomUUID();
    return Date.now().toString(36) + Math.random().toString(36).slice(2);
  };
})();

// ---------- 流式回答气泡：增量文本 → 节流渲染 Markdown ----------
// 上游 SSE 的增量又小又密（几十毫秒一段），两种极端都不行：逐段发预览请求会
// 打爆接口，逐段纯文本上屏则是在刷 Markdown 源码（**、|、### 一路乱跳）。
// 这里统一成一条绘制路径：
//   · 渲染输入永远是「当前收到的全部文本」，天然追平、不会倒流；
//   · 按 120ms 节流，且同一时刻只有一个预览请求在飞，杜绝并发响应乱序覆盖；
//   · 流结束时用服务端给的权威全文再画一次收尾，中间态一律不写纯文本。
window.nbStreamBubble = function (log) {
  var INTERVAL = 120;
  var MIN_GROWTH = 6;        // 增量太小时先攒着，少发几次预览请求

  var div = document.createElement('div');
  div.className = 'chat-msg assistant md-bubble streaming';
  log.appendChild(div);
  log.scrollTop = log.scrollHeight;

  var text = '';             // 已收到的全部文本
  var rendered = null;       // 上次成功渲染的文本
  var inflight = false;
  var timer = null;
  var finished = false;
  var caret = null;

  // 只有用户本来就在底部时才跟随新内容；往上翻看历史时不打断他
  function atBottom(stick) {
    if (stick) log.scrollTop = log.scrollHeight;
  }
  function nearBottom() {
    return log.scrollHeight - log.scrollTop - log.clientHeight < 60;
  }

  // 收尾光标：单独一个 span，渲染会把它清掉，所以每次画完重新挂回去
  function showCaret(on) {
    if (on) {
      if (!caret) {
        caret = document.createElement('span');
        caret.className = 'stream-caret';
      }
      div.appendChild(caret);
    } else if (caret && caret.parentNode) {
      caret.parentNode.removeChild(caret);
    }
  }

  function paint() {
    timer = null;
    if (inflight || !text || text === rendered) return;
    // 未收尾时攒够一点再画，避免每个 token 都走一趟预览接口
    if (!finished && rendered !== null && text.length - rendered.length < MIN_GROWTH) {
      schedule();
      return;
    }
    inflight = true;
    var body = text;
    var stick = nearBottom();
    fetch('/markdown/preview', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text: body })
    }).then(function (res) { return res.json(); }).then(function (data) {
      inflight = false;
      if (typeof data.html === 'string') div.innerHTML = data.html;
      else div.textContent = body;
      rendered = body;                   // 无论成功与否都推进，避免原地重试
      showCaret(!finished);
      atBottom(stick);
      if (text !== rendered) {
        if (finished) paint(); else schedule();
      }
    }).catch(function () {
      inflight = false;
      if (rendered === null) {           // 预览接口不可用：退化成纯文本，别留空气泡
        div.textContent = text;
        rendered = text;
        showCaret(!finished);
        atBottom(stick);
      }
      if (!finished && text !== rendered) schedule();
    });
  }

  function schedule() {
    if (timer) return;
    timer = setTimeout(paint, INTERVAL);
  }

  return {
    el: div,
    text: function () { return text; },
    push: function (delta) {
      if (finished || !delta) return;
      text += delta;
      if (rendered === null) paint();    // 首段立刻出字，别让气泡空白
      else schedule();
    },
    finish: function (full) {
      finished = true;
      if (typeof full === 'string' && full) text = full;
      if (timer) { clearTimeout(timer); timer = null; }
      div.classList.remove('streaming');
      showCaret(false);
      paint();                           // 在飞请求会在回来时看到 finished 再补画一次
    }
  };
};

// ---------- 本地目录选择弹窗 ----------
// 页面里放 _folder_picker.html 提供的弹窗骨架（固定 id），这里把「浏览…」
// 按钮和某个输入框接起来：点开列盘符 → 逐层进目录 → 选中后把路径写回输入框。
// 目录列表由本地服务 /knowledge/browse 提供（只列目录，不读文件内容）。
window.nbFolderPicker = function (openBtn, inputEl) {
  var modal = document.getElementById('kbrowse');
  if (!openBtn || !inputEl || !modal) return;

  var pathEl = document.getElementById('kbrowse-path');
  var listEl = document.getElementById('kbrowse-list');
  var upBtn = document.getElementById('kbrowse-up');
  var selectBtn = document.getElementById('kbrowse-select');
  var closeBtn = document.getElementById('kbrowse-close');
  var curPath = '';
  var curParent = null;

  function load(path) {
    fetch('/knowledge/browse?path=' + encodeURIComponent(path))
      .then(function (res) { return res.json(); })
      .then(function (data) {
        curPath = data.path || '';
        curParent = data.parent;
        pathEl.textContent = curPath || '选择盘符';
        upBtn.disabled = !curParent;
        selectBtn.disabled = !curPath;
        listEl.innerHTML = '';
        if (!data.entries.length) {
          var empty = document.createElement('li');
          empty.className = 'kbrowse-empty';
          empty.textContent = data.missing ? '（目录不存在）' : '（没有子文件夹）';
          listEl.appendChild(empty);
        }
        data.entries.forEach(function (name) {
          var li = document.createElement('li');
          li.textContent = name;
          li.addEventListener('click', function () {
            // 顶层条目本身是盘符（带反斜杠），目录层直接拼到当前路径后
            var target = curPath
              ? curPath.replace(/[\\\/]+$/, '') + '\\' + name
              : name;
            load(target);
          });
          listEl.appendChild(li);
        });
      });
  }

  openBtn.addEventListener('click', function () {
    load(inputEl.value.trim());
    modal.hidden = false;
  });
  upBtn.addEventListener('click', function () { load(curParent || ''); });
  selectBtn.addEventListener('click', function () {
    if (!curPath) return;
    inputEl.value = curPath;
    modal.hidden = true;
  });
  closeBtn.addEventListener('click', function () { modal.hidden = true; });
  modal.addEventListener('click', function (e) {
    if (e.target === modal) modal.hidden = true;
  });
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape') modal.hidden = true;
  });
};

// ---------- 完整上下文调试页：按轮展开 / 收起 ----------
// 工具调用链一长，逐条点开很累，这里给「展开全部 / 收起全部」两个按钮：
// 展开时连轮内的每条消息一起打开，收起时连轮带消息一起合上。
(function () {
  var list = document.querySelector('[data-ctx-turns]');
  if (!list) return;
  document.querySelectorAll('[data-ctx-toggle]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var open = btn.getAttribute('data-ctx-toggle') === 'open';
      list.querySelectorAll('details').forEach(function (d) { d.open = open; });
    });
  });
})();
