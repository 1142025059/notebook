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
        .then(function (data) {
          body.innerHTML = data.html;
          if (window.nbMath) window.nbMath.render(body);   // 预览里的 $...$ 公式
        })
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

// ---------- 未保存草稿：本地自动暂存，回来可恢复 ----------
// 表单加 data-draft="<稳定键>" 即启用（同一道题的答案/评审各用一个键）：
//   · 输入停顿 500ms 写 localStorage，刷新、误关标签页、点返回都不丢；
//   · 再进编辑页时草稿与已保存内容不一致就自动恢复，顶部提示可一键撤销；
//   · 保存成功后页面以新内容重开，草稿与基线一致，自动清掉，不会反复提示；
//   · AI 填入会整页覆盖，成功时主动丢弃旧草稿（模板里调 nbDraftDrop）。
// 只在本地浏览器暂存，不上传、不跨设备；隐私模式下存储不可用时静默降级。
(function () {
  var PREFIX = 'nb:draft:';
  var DELAY = 500;

  var store = null;
  try {
    localStorage.setItem('nb:probe', '1');
    localStorage.removeItem('nb:probe');
    store = localStorage;
  } catch (_) { return; }

  // 与服务端 clean_empty_headings + strip 对齐：只用于判断「草稿是否已经保存过」，
  // 不改变用户实际编辑的内容，避免空标题/多余空行让保存后仍提示有草稿。
  function norm(text) {
    return String(text == null ? '' : text)
      .replace(/\r\n?/g, '\n')
      .replace(/^[ \t]*#{1,6}[ \t]*$/gm, '')
      .replace(/\n{3,}/g, '\n\n')
      .trim();
  }

  function fields(form) {
    return Array.prototype.slice.call(form.querySelectorAll('input, textarea, select'));
  }

  function skipped(type) {
    return type === 'hidden' || type === 'submit' || type === 'button' ||
           type === 'reset' || type === 'file';
  }

  function snapshot(form) {
    var data = {};
    fields(form).forEach(function (el) {
      if (!el.name || el.disabled) return;
      var type = (el.type || '').toLowerCase();
      if (skipped(type)) return;
      if (type === 'checkbox' || type === 'radio') {
        if (el.checked) data[el.name] = el.value;
        return;
      }
      data[el.name] = el.value;
    });
    return data;
  }

  function same(a, b) {
    var keys = Object.keys(a);
    if (keys.length !== Object.keys(b).length) return false;
    for (var i = 0; i < keys.length; i++) {
      if (norm(a[keys[i]]) !== norm(b[keys[i]])) return false;
    }
    return true;
  }

  function read(key) {
    try {
      var raw = store.getItem(key);
      return raw ? JSON.parse(raw) : null;
    } catch (_) { return null; }
  }

  function write(key, data) {
    try {
      store.setItem(key, JSON.stringify({ at: Date.now(), data: data }));
      return true;
    } catch (_) { return false; }
  }

  // 当天只显示时分，隔天的草稿带上月日，避免「02:38」看不出是哪天的
  function hhmm(ts) {
    var d = new Date(ts || Date.now());
    var now = new Date();
    function pad(n) { return (n < 10 ? '0' : '') + n; }
    var prefix = d.toDateString() === now.toDateString()
      ? '' : (d.getMonth() + 1) + '-' + d.getDate() + ' ';
    return prefix + pad(d.getHours()) + ':' + pad(d.getMinutes());
  }

  function makeBar(form) {
    var bar = document.createElement('div');
    bar.className = 'draft-bar';
    bar.hidden = true;
    form.insertBefore(bar, form.firstChild);
    return bar;
  }

  function paintBar(bar, text, actionText, onAction) {
    // 文本没变就不重建 DOM（自动保存每 500ms 调一次，避免无谓的闪烁）
    if (bar.dataset.text === text && bar.dataset.action === (actionText || '')) {
      bar.hidden = false;
      return;
    }
    bar.dataset.text = text;
    bar.dataset.action = actionText || '';
    bar.innerHTML = '';
    var span = document.createElement('span');
    span.className = 'draft-text';
    span.textContent = text;
    bar.appendChild(span);
    if (actionText) {
      var btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'btn small ghost';
      btn.textContent = actionText;
      btn.addEventListener('click', onAction);
      bar.appendChild(btn);
    }
    bar.hidden = false;
  }

  document.querySelectorAll('form[data-draft]').forEach(function (form) {
    var key = PREFIX + form.getAttribute('data-draft');
    var bar = makeBar(form);
    var base = snapshot(form);
    var timer = null;
    var pending = false;      // 有改动还没写进本地存储（正常情况 500ms 内就落盘）
    var submittedAt = 0;      // 刚提交完正在跳转，别再用 beforeunload 拦一道
    var restoring = false;

    function apply(data) {
      restoring = true;
      fields(form).forEach(function (el) {
        if (!el.name || !(el.name in data)) return;
        var type = (el.type || '').toLowerCase();
        if (type === 'checkbox' || type === 'radio') {
          el.checked = el.value === data[el.name];
        } else if (!skipped(type)) {
          el.value = data[el.name];
        }
        // 通知分屏预览等监听者重新渲染
        el.dispatchEvent(new Event('input', { bubbles: true }));
        el.dispatchEvent(new Event('change', { bubbles: true }));
      });
      restoring = false;
    }

    function isDirty() {
      return !same(snapshot(form), base);
    }

    function flush() {
      if (timer) { clearTimeout(timer); timer = null; }
      if (restoring) return;
      if (!isDirty()) {
        try { store.removeItem(key); } catch (_) {}
        pending = false;
        return;
      }
      if (write(key, snapshot(form))) {
        pending = false;
        paintBar(bar, '草稿已自动保存 ' + hhmm() + '（关闭页面后可恢复）');
      }
    }

    function schedule() {
      if (restoring) return;
      pending = true;
      if (timer) clearTimeout(timer);
      timer = setTimeout(flush, DELAY);
    }

    var draft = read(key);
    if (draft && draft.data) {
      if (!same(draft.data, base)) {
        apply(draft.data);
        paintBar(bar, '已恢复 ' + hhmm(draft.at) + ' 的未保存草稿', '撤销恢复', function () {
          apply(base);
          try { store.removeItem(key); } catch (_) {}
          bar.hidden = true;
        });
      } else {
        // 草稿和已保存内容一致：说明上次保存成功了，直接清掉
        try { store.removeItem(key); } catch (_) {}
      }
    }

    form.addEventListener('input', schedule);
    form.addEventListener('change', schedule);

    // 提交前落一次草稿：保存成功重开时能对上并自动清理；服务端报错也不丢内容
    form.addEventListener('submit', function (e) {
      // 删除/作废类操作：内容不会入库，草稿也没必要留着
      if (e.submitter && e.submitter.hasAttribute('data-draft-discard')) {
        if (timer) { clearTimeout(timer); timer = null; }
        try { store.removeItem(key); } catch (_) {}
        return;
      }
      flush();
      submittedAt = Date.now();
    }, true);

    window.addEventListener('pagehide', flush);

    // 只在「改动还没落进本地草稿」时拦一下（如刚打完字就关页面、存储写不进去），
    // 已经自动保存过的就不再打扰；本地存了草稿的离开，回来能恢复。
    window.addEventListener('beforeunload', function (e) {
      if (Date.now() - submittedAt < 3000 || !pending) return;
      e.preventDefault();
      e.returnValue = '';
    });

    // AI 填入成功：整页会被新内容覆盖，旧草稿必须让位，否则下次进来会「恢复」回旧文本
    form.nbDraftDrop = function () {
      if (timer) { clearTimeout(timer); timer = null; }
      try { store.removeItem(key); } catch (_) {}
      base = snapshot(form);
      bar.hidden = true;
    };
  });

  window.nbDraftDrop = function (form) {
    if (form && form.nbDraftDrop) form.nbDraftDrop();
  };

  // 只读态（如题目详情页）提示还有草稿，点「编辑回答」即可恢复。
  // 草稿比已保存内容还旧说明那次保存成功了，直接清掉，别误报「有草稿」。
  document.querySelectorAll('[data-draft-hint]').forEach(function (el) {
    var key = PREFIX + el.getAttribute('data-draft-hint');
    var rec = read(key);
    if (!rec || !rec.data) return;
    var saved = el.getAttribute('data-draft-saved') || '';
    var savedAt = saved ? Date.parse(saved.replace(' ', 'T')) : 0;
    // updated_at 只精确到秒，草稿时间是毫秒，留 2 秒余量再判定「已保存」
    if (savedAt && rec.at <= savedAt + 2000) {
      try { store.removeItem(key); } catch (_) {}
      return;
    }
    el.textContent = '有未保存的草稿（' + hhmm(rec.at) + '）';
    el.hidden = false;
  });

  // 新建成功后（如 ?created=1）：清掉「新建」表单的草稿，别把上一篇内容带进下一篇
  document.querySelectorAll('[data-draft-clear]').forEach(function (el) {
    (el.getAttribute('data-draft-clear') || '').split(',').forEach(function (name) {
      if (!name) return;
      try { store.removeItem(PREFIX + name); } catch (_) {}
    });
  });
})();

// ---------- 回答自动保存：输入即入库，没有草稿中间态 ----------
// 编辑回答时停顿 800ms 就把内容写进正式的回答（不是本地草稿）：
//   · 状态行显示「保存中… / 已保存 05:34 / 保存失败」；
//   · 点「返回」「完成」会先等最后一段落库再跳转，详情页不会读到旧内容；
//   · 关页面、切后台用 sendBeacon 兜底；
//   · 清空内容等于删掉这份回答，详情页回到「尚未填写回答」。
(function () {
  var DELAY = 800;

  function timeOf(savedAt) {
    var m = /(\d{2}:\d{2})/.exec(String(savedAt || '').slice(11));
    return m ? m[1] : '';
  }

  document.querySelectorAll('form[data-autosave]').forEach(function (form) {
    var url = form.getAttribute('data-autosave');
    var field = form.querySelector('textarea[name="content"], input[name="content"]');
    var status = form.querySelector('[data-save-status]');
    if (!url || !field || !status) return;

    var timer = null;
    var saving = false;
    var lastSaved = field.value;     // 服务端当前保存的内容
    var retry = 0;

    function paint(text, isError) {
      status.textContent = text;
      status.classList.toggle('err', !!isError);
    }

    function persist() {
      if (timer) { clearTimeout(timer); timer = null; }
      if (saving) return;
      var content = field.value;
      if (content === lastSaved) return;
      saving = true;
      paint('保存中…');
      fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ content: content })
      }).then(function (res) {
        if (!res.ok) throw new Error('HTTP ' + res.status);
        return res.json();
      }).then(function (data) {
        saving = false;
        retry = 0;
        lastSaved = content;
        var at = timeOf(data.saved_at);
        paint(content.trim()
          ? '已保存' + (at ? ' ' + at : '')
          : '已清空，这份回答已删除');
        if (field.value !== lastSaved) persist();   // 请求在飞时又改了，接着存
      }).catch(function () {
        saving = false;
        retry += 1;
        paint('保存失败，内容还在，正在重试…', true);
        timer = setTimeout(persist, Math.min(2000 * retry, 10000));
      });
    }

    field.addEventListener('input', function () {
      if (timer) clearTimeout(timer);
      timer = setTimeout(persist, DELAY);
    });

    // 存完再走：轮询等最后一次写入落库，最多等 3 秒（服务挂了也别把页面卡死）
    function flushThen(done) {
      if (timer) { clearTimeout(timer); timer = null; }
      var started = Date.now();
      (function wait() {
        if (!saving && field.value === lastSaved) { done(); return; }
        if (Date.now() - started > 3000) { done(); return; }
        persist();
        setTimeout(wait, 100);
      })();
    }

    // 提交前先把最后一段内容落库，再按「点下去的那个按钮」提交：
    // 按钮可以带自己的 formaction（如「持久化回答」），不能一律 form.submit()
    // 打到表单默认地址，否则点了会变成保存而不是记版本。
    //
    // 注意：requestSubmit 不能在 submit 事件里同步调用——浏览器按「重入提交」直接忽略，
    // 表现就是「完成」点下去毫无反应（内容已保存时 flushThen 是同步回调，必踩）。
    // 放到下一轮任务里再提交，submit 事件已经派发完，才算一次新的提交。
    var bypass = false;
    form.addEventListener('submit', function (e) {
      if (bypass) return;                  // 第二次进来是脚本自己触发的，正常提交
      e.preventDefault();
      var submitter = e.submitter || null;
      flushThen(function () {
        setTimeout(function () {
          if (form.requestSubmit) {
            bypass = true;
            try {
              if (submitter) form.requestSubmit(submitter);
              else form.requestSubmit();
            } finally {
              bypass = false;
            }
            return;
          }
          // 老浏览器没有 requestSubmit：临时换成按钮的 formaction 再提交
          var action = submitter && submitter.getAttribute('formaction');
          var original = form.getAttribute('action');
          if (action) form.setAttribute('action', action);
          form.submit();
          if (action) form.setAttribute('action', original || '');
        }, 0);
      });
    }, true);

    form.addEventListener('click', function (e) {
      var link = e.target.closest ? e.target.closest('a[href]') : null;
      if (!link) return;
      if (!saving && field.value === lastSaved) return;   // 已落盘，正常跳
      e.preventDefault();
      var href = link.href;
      flushThen(function () { location.href = href; });
    });

    // 关页面 / 切到后台：把最后一段还没发出去的内容兜底发走
    function beacon() {
      if (saving || field.value === lastSaved) return;
      var payload = JSON.stringify({ content: field.value });
      if (navigator.sendBeacon) {
        var blob = new Blob([payload], { type: 'application/json' });
        if (navigator.sendBeacon(url, blob)) return;
      }
      try {
        fetch(url, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: payload,
          keepalive: true
        });
      } catch (_) {}
    }

    window.addEventListener('pagehide', beacon);
    document.addEventListener('visibilitychange', function () {
      if (document.visibilityState === 'hidden') beacon();
    });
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

// ---------- 每轮消耗计费：气泡下方按钮 + 弹层明细（类似 DeepSeek「本轮消耗额度」） ----------
// 数据来自服务端 billing 快照：模型、输入缓存命中/未命中与输出三档的单价/用量/金额、
// 合计金额、本轮结束后的上下文窗口占用。历史消息由模板输出 .bill-slot[data-billing]，
// 流式回答在 done 事件后用 nbBillAttach 挂到气泡下方；两者共用同一套弹层渲染。
(function () {
  var ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" ' +
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
    '<ellipse cx="12" cy="6" rx="7" ry="3"/><path d="M5 6v6c0 1.7 3.1 3 7 3s7-1.3 7-3V6"/>' +
    '<path d="M5 12v6c0 1.7 3.1 3 7 3s7-1.3 7-3v-6"/></svg>';

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function fmtInt(n) {
    n = Math.max(0, Math.round(Number(n) || 0));
    return String(n).replace(/\B(?=(\d{3})+(?!\d))/g, ',');
  }
  function fmtPrice(n) {
    n = Number(n) || 0;
    if (!isFinite(n)) return '0';
    var s = n.toFixed(6).replace(/\.?0+$/, '');
    return s || '0';
  }
  function fmtYuan(n) {
    n = Number(n) || 0;
    if (!isFinite(n)) return '0';
    var s = n.toFixed(8).replace(/\.?0+$/, '');
    return s || '0';
  }
  function fmtPct(pct) {
    var v = Number(pct) || 0;
    return String(Math.round(v * 10) / 10) + '%';
  }

  function section(title, price, tokens, amount) {
    return '<div class="bill-sec">' +
      '<div class="bill-sec-title">' + title + '</div>' +
      '<div class="bill-line"><span>单价</span><span>' + fmtPrice(price) + ' 元 / 百万 tokens</span></div>' +
      '<div class="bill-line"><span>用量</span><span>' + fmtInt(tokens) + ' tokens</span></div>' +
      '<div class="bill-line"><span>金额</span><span>' + fmtYuan(amount) + ' 元</span></div>' +
      '</div>';
  }

  function buildCard(bill) {
    var prices = bill.prices || {};
    var amounts = bill.amounts || {};
    var model = bill.model || '未记录模型';
    var provider = bill.provider ? ' · ' + esc(bill.provider) : '';
    var sub = (bill.estimated ? '历史消息按当前单价估算（未记录缓存明细）' : '按当前单价计算') +
              ' · ' + esc(model) + provider;
    var foot;
    if (bill.context_window > 0) {
      var p = Math.min(100, Math.max(0, Number(bill.context_used_pct) || 0));
      foot = '<span class="bill-ring" style="--p:' + p.toFixed(2) + '%"></span>' +
             '<span>截至本轮，对话长度已用 ' + fmtPct(p) + '</span>';
    } else {
      foot = '<span class="bill-ring" style="--p:0%"></span>' +
             '<span>截至本轮，对话长度已用 —（未配置上下文窗口）</span>';
    }
    var footTitle = '本轮上下文 ' + fmtInt(bill.context_used || 0) + ' tokens' +
      (bill.context_window ? ' / 窗口 ' + fmtInt(bill.context_window) + ' tokens' : '');
    return '<div class="bill-head">' +
        '<div class="bill-head-left"><span class="bill-ico" aria-hidden="true">' + ICON + '</span>' +
        '<span class="bill-title">本轮消耗额度</span>' +
        (bill.estimated ? '<span class="bill-badge">估算</span>' : '') +
        '</div><div class="bill-total">' + fmtYuan(bill.total) + ' 元</div></div>' +
      '<div class="bill-sub">' + sub + '</div>' +
      '<div class="bill-divider"></div>' +
      section('输入 缓存命中', prices.cache_hit, bill.cache_hit_tokens, amounts.cache_hit) +
      section('输入 缓存未命中', prices.cache_miss, bill.cache_miss_tokens, amounts.cache_miss) +
      section('输出', prices.output, bill.completion_tokens, amounts.output) +
      '<div class="bill-divider"></div>' +
      '<div class="bill-foot" title="' + esc(footTitle) + '">' + foot + '</div>';
  }

  var pop = null;
  function ensurePop() {
    if (pop) return pop;
    pop = document.createElement('div');
    pop.className = 'bill-popover';
    pop.id = 'bill-popover';
    pop.hidden = true;
    pop.setAttribute('role', 'dialog');
    pop.setAttribute('aria-label', '本轮消耗明细');
    document.body.appendChild(pop);
    return pop;
  }
  function hidePop() {
    if (!pop || pop.hidden) return;
    pop.hidden = true;
    var active = document.querySelector('.bill-toggle[aria-expanded="true"]');
    if (active) active.setAttribute('aria-expanded', 'false');
  }
  function showPop(btn) {
    var bill = btn._bill;
    if (!bill) return;
    var el = ensurePop();
    el.innerHTML = buildCard(bill);
    el.hidden = false;
    btn.setAttribute('aria-expanded', 'true');
    var rect = btn.getBoundingClientRect();
    var vw = document.documentElement.clientWidth || window.innerWidth;
    var vh = document.documentElement.clientHeight || window.innerHeight;
    var pw = el.offsetWidth;
    var ph = el.offsetHeight;
    var left = Math.min(Math.max(8, rect.left), Math.max(8, vw - pw - 8));
    var top = rect.bottom + 8;
    if (top + ph > vh - 8) top = Math.max(8, rect.top - ph - 8);
    el.style.left = left + 'px';
    el.style.top = top + 'px';
  }

  function initSlot(slot) {
    if (!slot || slot.dataset.ready === '1') return;
    var bill;
    try { bill = JSON.parse(slot.dataset.billing || ''); } catch (_) { return; }
    if (!bill || typeof bill.total !== 'number') return;
    slot.dataset.ready = '1';
    var btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'bill-toggle';
    btn.setAttribute('aria-haspopup', 'dialog');
    btn.setAttribute('aria-expanded', 'false');
    btn.title = '查看本轮消耗明细';
    btn.innerHTML = ICON + '<span>本轮消耗 ' + fmtYuan(bill.total) + ' 元</span>';
    btn._bill = bill;
    slot.appendChild(btn);
  }

  window.nbBillInit = function (root) {
    (root || document).querySelectorAll('.bill-slot').forEach(initSlot);
  };
  // 流式回答收尾：在回答气泡下方挂一个计费按钮（服务端 done 事件带回 billing 快照）
  window.nbBillAttach = function (bubble, bill) {
    if (!bubble || !bill || typeof bill.total !== 'number') return;
    var row = document.createElement('div');
    row.className = 'chat-bill-row';
    var slot = document.createElement('span');
    slot.className = 'bill-slot';
    slot.dataset.billing = JSON.stringify(bill);
    row.appendChild(slot);
    bubble.insertAdjacentElement('afterend', row);
    initSlot(slot);
  };

  document.addEventListener('click', function (e) {
    var btn = e.target.closest ? e.target.closest('.bill-toggle') : null;
    if (btn) {
      e.preventDefault();
      var opening = !(pop && !pop.hidden && btn.getAttribute('aria-expanded') === 'true');
      hidePop();
      if (opening) showPop(btn);
      return;
    }
    if (pop && !pop.hidden && !(e.target.closest && e.target.closest('#bill-popover'))) {
      hidePop();
    }
  });
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape') hidePop();
  });
  window.addEventListener('scroll', function (e) {
    if (pop && !pop.hidden && e.target && pop.contains && pop.contains(e.target)) return;
    hidePop();
  }, true);
  window.addEventListener('resize', hidePop);
  document.addEventListener('DOMContentLoaded', function () { window.nbBillInit(document); });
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

  // 通知服务端停止本轮：生成器会把已经生成的部分落库，再收尾。
  // 请求失败也不阻塞界面上的停止。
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

// ---------- 流式回答气泡：增量文本 → 前端本地渲染 Markdown ----------
// 上游 SSE 的增量又小又密（几十毫秒一段）。早期实现是每帧把全文 POST 到
// /markdown/preview 换 HTML，渲染因此变成一次网络往返：只要某个请求慢下来，
// 「同一时刻只允许一个」的闸门就会把后面所有帧堵死，屏幕上停在旧内容，直到
// 流结束才一次性补画——用户看到的就是「憋一会儿然后整段蹦出来」。
//
// 现在按业界做法在前端本地渲染：
//   · marked 在浏览器里转 HTML，不再有每帧的网络往返，也不会被连接数卡住；
//   · 按空行切块，已完成的块渲染一次就固定，只有尾块随增长重渲染，成本与
//     回答长度基本无关（旧的全文重排是 O(n)，越长越慢）；
//   · 代码围栏内的空行不参与切块，避免半截 ``` 把后面的结构吞掉；
//   · 流结束时再用服务端 /markdown/preview 覆盖一次，保证与历史消息、题目
//     详情页的渲染结果完全一致（过程用快的，收尾用准的）；
//   · marked 没加载成功时退回服务端逐帧渲染，并给预览请求加超时兜底。
window.nbStreamBubble = function (log) {
  var INTERVAL = 120;
  var MIN_GROWTH = 6;        // 服务端路径：增量太小时先攒着，少发几次请求
  var LOCAL_DELAY = 16;      // 本地路径：按帧节流，渲染成本可忽略
  var PREVIEW_TIMEOUT = 3000;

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
  var canRenderLocally = !!(window.marked && window.marked.parse);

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

  // ---- 本地渲染（marked）：按块增量，只重排尾块 ----
  var committed = 0;         // 已定稿的块数
  var tailEl = null;         // 尾块容器（内容还在增长）
  var tailSrc = null;        // 尾块上次渲染的源文本

  function mdHtml(src) {
    try { return window.marked.parse(src); } catch (_) { return ''; }
  }

  // 按空行切块；代码围栏（``` / ~~~）内部的空行不算分界
  function splitBlocks(src) {
    var blocks = [];
    var buf = [];
    var inFence = false;
    var lines = src.split('\n');
    for (var i = 0; i < lines.length; i++) {
      var line = lines[i];
      if (/^\s*(```|~~~)/.test(line)) inFence = !inFence;
      if (!inFence && line.trim() === '' && buf.length) {
        blocks.push(buf.join('\n'));
        buf = [];
        continue;
      }
      buf.push(line);
    }
    if (buf.length) blocks.push(buf.join('\n'));
    return blocks;
  }

  function paintLocal() {
    timer = null;
    if (!text) return;
    var stick = nearBottom();
    var blocks = splitBlocks(text);
    if (!blocks.length) return;

    if (blocks.length - 1 < committed) {   // 结构回退（极少见）：整体重建
      div.innerHTML = '';
      committed = 0;
      tailEl = null;
      tailSrc = null;
    }
    // 除最后一块外全部定稿；上一轮的尾块直接转正，避免重复节点
    while (committed < blocks.length - 1) {
      var el = tailEl;
      if (!el) {
        el = document.createElement('div');
        div.appendChild(el);
      }
      el.className = 'md-block';
      el.innerHTML = mdHtml(blocks[committed]);
      tailEl = null;
      committed += 1;
    }
    if (!tailEl) {
      tailEl = document.createElement('div');
      tailEl.className = 'md-block md-tail';
      div.appendChild(tailEl);
    }
    var src = blocks[blocks.length - 1];
    if (src !== tailSrc) {
      tailEl.innerHTML = mdHtml(src);
      tailSrc = src;
    }
    rendered = text;
    showCaret(!finished);
    atBottom(stick);
  }

  // ---- 服务端渲染（marked 不可用时的退路）：每帧一次请求，带超时 ----
  function paintServer() {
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
    var ctrl = window.AbortController ? new AbortController() : null;
    var killer = ctrl ? setTimeout(function () { ctrl.abort(); }, PREVIEW_TIMEOUT) : null;
    fetch('/markdown/preview', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text: body }),
      signal: ctrl ? ctrl.signal : undefined
    }).then(function (res) { return res.json(); }).then(function (data) {
      if (killer) clearTimeout(killer);
      inflight = false;
      if (typeof data.html === 'string') div.innerHTML = data.html;
      else div.textContent = body;
      if (window.nbMath) window.nbMath.render(div);   // 服务端渲染的 $...$ 公式
      rendered = body;                   // 无论成功与否都推进，避免原地重试
      showCaret(!finished);
      atBottom(stick);
      if (text !== rendered) {
        if (finished) paintServer(); else schedule();
      }
    }).catch(function () {
      if (killer) clearTimeout(killer);
      inflight = false;                  // 超时也放行下一帧，不再无限期堵着
      if (rendered === null) {           // 预览接口不可用：退化成纯文本，别留空气泡
        div.textContent = text;
        rendered = text;
        showCaret(!finished);
        atBottom(stick);
      }
      if (!finished && text !== rendered) schedule();
    });
  }

  // 收尾：用服务端渲染覆盖一次，保证与历史消息、详情页完全一致
  function paintFinal() {
    if (inflight) return;
    var body = text;
    var stick = nearBottom();
    inflight = true;
    fetch('/markdown/preview', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text: body })
    }).then(function (res) { return res.json(); }).then(function (data) {
      inflight = false;
      if (typeof data.html === 'string') {
        div.innerHTML = data.html;       // 服务端权威渲染
        committed = 0;
        tailEl = null;
        tailSrc = null;
        // 流式过程中按块渲染的是 Markdown 原文，公式要等收尾这一趟才排版
        if (window.nbMath) window.nbMath.render(div);
      }
      rendered = body;
      atBottom(stick);
    }).catch(function () { inflight = false; });
  }

  function schedule() {
    if (timer) return;
    timer = setTimeout(canRenderLocally ? paintLocal : paintServer,
                       canRenderLocally ? LOCAL_DELAY : INTERVAL);
  }

  return {
    el: div,
    text: function () { return text; },
    push: function (delta) {
      if (finished || !delta) return;
      text += delta;
      if (rendered === null) {           // 首段立刻出字，别让气泡空白
        if (canRenderLocally) paintLocal(); else paintServer();
      } else {
        schedule();
      }
    },
    finish: function (full) {
      finished = true;
      if (typeof full === 'string' && full) text = full;
      if (timer) { clearTimeout(timer); timer = null; }
      div.classList.remove('streaming');
      showCaret(false);
      if (canRenderLocally) {
        paintLocal();                    // 先把最后一帧补上
        showCaret(false);
        paintFinal();                    // 再用服务端渲染收尾，样式与历史消息对齐
      } else {
        paintServer();                   // 在飞请求会在回来时看到 finished 再补画一次
      }
    }
  };
};

// ---------- 聊天面板：乐观上屏 + SSE 流式回答 ----------
// 知识问答 / 简历询问 / 知识总结问答三个页面共用同一套交互：发送时先把用户
// 消息乐观上屏，回答以 SSE 流式回来（delta / reasoning / done / stopped /
// error 五种事件），正文增量交给 nbStreamBubble 渲染。模板里在
// DOMContentLoaded 时调一次（本文件是 defer 加载，内联脚本执行时还没定义）。
//
// opts：log / form / input / sendBtn / sendUrl / stopUrl 必填；
//       thinkBtn + thinkKey 有值才显示「深度思考」按轮开关（状态记 localStorage）；
//       ctxUsage 传上下文指示元素，savedHint 是「已沉淀草稿」提示文案，
//       empty 是空状态提示块（首次发送时移除），onDone 在每轮回答落定后调用
//       （如把首屏隐藏的「重新开始」按钮放出来）；
//       compose(question) 可选：发送前把输入内容加工成真正下发的消息（如拼上引用
//       的选中内容），失败时输入框仍还原用户原始输入；onSent 在下发时调用（如清掉
//       引用条），onError 在失败回滚后调用（如把引用条恢复回来）。
window.nbChatPanel = function (opts) {
  var log = opts.log, form = opts.form, input = opts.input, sendBtn = opts.sendBtn;
  var abortCtrl = null;
  var turnId = '';
  var composer = null;
  var empty = opts.empty || null;

  // 深度思考：逐轮开关，状态记在本地，刷新后保持上次选择
  var thinkBtn = opts.thinkBtn || null;
  var thinkOn = false;
  var canThink = function () { return !opts.canThink || opts.canThink(); };
  var syncThink = function () {
    if (!thinkBtn) return;
    var allowed = canThink();
    thinkBtn.disabled = !allowed;
    thinkBtn.classList.toggle('on', thinkOn && allowed);
    thinkBtn.setAttribute('aria-pressed', (thinkOn && allowed) ? 'true' : 'false');
    thinkBtn.title = !allowed
      ? '当前模式不调用模型，深度思考不可用'
      : (thinkOn ? '这一轮会先深度思考再回答（点击关闭）'
                 : '开启后这一轮先深度思考再回答（更慢、更费 token）');
  };
  function storeThink() {
    try { localStorage.setItem(opts.thinkKey, thinkOn ? '1' : '0'); } catch (_) {}
  }
  if (thinkBtn) {
    try { thinkOn = localStorage.getItem(opts.thinkKey) === '1'; } catch (_) {}
    thinkBtn.addEventListener('click', function () {
      if (!canThink()) return;
      thinkOn = !thinkOn;
      storeThink();
      syncThink();
      input.focus();
    });
    // 外部切换「是否回答」等模式时，通知这里刷新按钮可用状态
    thinkBtn.addEventListener('nb:sync-think', syncThink);
    syncThink();
  }
  log.scrollTop = log.scrollHeight;

  function stopTurn() {
    if (!abortCtrl) return;
    nbChatStop(opts.stopUrl, turnId);
    abortCtrl.abort();
  }

  // 生成中关闭 / 刷新页面：让服务端按停止收尾，已生成的部分留在对话里
  window.addEventListener('pagehide', function () {
    if (abortCtrl) nbChatStop(opts.stopUrl, turnId);
  });

  composer = nbChatInput(form, input, sendBtn, stopTurn);
  if (opts.ctxUsage) nbCtxInit(opts.ctxUsage);

  // 发送 / 停止时同步 busy 状态（外部可据此禁用「清空记录」等按钮，避免流式写入与清空竞态）
  function setBusy(next) {
    if (composer) composer.setBusy(next);
    if (opts.onBusy) opts.onBusy(!!next);
  }

  function bubble(role, html) {
    var div = document.createElement('div');
    div.className = 'chat-msg ' + role + (role === 'assistant' ? ' md-bubble' : '');
    if (role === 'assistant') div.innerHTML = html; else div.textContent = html;
    log.appendChild(div);
    log.scrollTop = log.scrollHeight;
    return div;
  }

  function hint(text) {
    var div = document.createElement('div');
    div.className = 'chat-hint';
    div.textContent = text;
    log.appendChild(div);
    log.scrollTop = log.scrollHeight;
    return div;
  }

  function errorTip(text) {
    var div = document.createElement('div');
    div.className = 'chat-err';
    div.textContent = text;
    log.appendChild(div);
    log.scrollTop = log.scrollHeight;
    return div;
  }

  // 召回题目入口列表（与 summary_detail.html 历史消息里的结构一致）：
  // 每道题默认折叠成一行入口，点开后是「题目 + 对应的回答」（文章里该题目的原文）。
  // recall.items 是 TOP-K 列表；旧消息只有单条引用字段，按一条无正文的入口兼容。
  function recallMeta(recall) {
    var parts = [];
    if (recall.mode_label) parts.push(recall.mode_label);
    if (recall.section) parts.push(recall.section);
    if (recall.bm25 !== null && recall.bm25 !== undefined) {
      parts.push('BM25 ' + Number(recall.bm25).toFixed(2));
    }
    if (recall.vector !== null && recall.vector !== undefined) {
      parts.push('向量 ' + Number(recall.vector).toFixed(3));
    }
    return parts.join(' · ');
  }

  function recallSourceText(recall) {
    var parts = [];
    if (recall.category_name) parts.push('知识库：' + recall.category_name);
    if (recall.summary_title) parts.push('文章：《' + recall.summary_title + '》');
    else if (recall.category_name) parts.push('文章：未知');
    return parts.join(' · ');
  }

  function recallMarkdown(src) {
    if (window.marked && window.marked.parse) {
      try { return window.marked.parse(src || ''); } catch (_) {}
    }
    var tmp = document.createElement('div');
    tmp.textContent = src || '';
    return tmp.innerHTML;
  }

  function recallCard(recall) {
    if (!recall) return null;
    var items = Array.isArray(recall.items) ? recall.items.slice() : [];
    if (!items.length && recall.title) items = [recall];
    items = items.filter(function (item) { return item && item.title; });
    if (!items.length) return null;
    return buildRecallBox(items, recall);
  }

  // 一次召回的结果统一包在一个大框里：顶部是「本次召回结果 · 策略 · 数量」，
  // 里面每道题是一行入口按钮（不再原地展开），点开由页面弹窗展示题目 + 回答。
  function buildRecallBox(items, recall) {
    var box = document.createElement('div');
    box.className = 'chat-recall-box';
    var total = items.length;
    var head = document.createElement('div');
    head.className = 'recall-box-head';
    var boxTitle = document.createElement('span');
    boxTitle.className = 'recall-box-title';
    boxTitle.textContent = '本次召回结果';
    var boxMeta = document.createElement('span');
    boxMeta.className = 'recall-box-meta';
    boxMeta.textContent = (recall.mode_label || '') + ' · 共 ' + total + ' 道题目';
    head.appendChild(boxTitle);
    head.appendChild(boxMeta);
    box.appendChild(head);

    var list = document.createElement('div');
    list.className = 'recall-box-list';
    items.forEach(function (item, idx) {
      var btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'recall-item';
      btn.setAttribute('aria-haspopup', 'dialog');
      btn.title = '点击查看题目与对应回答';

      var rank = document.createElement('span');
      rank.className = 'recall-rank';
      rank.textContent = String(idx + 1);

      var main = document.createElement('span');
      main.className = 'recall-item-body';
      var sourceText = recallSourceText(item);
      if (sourceText) {
        var source = document.createElement('span');
        source.className = 'recall-source';
        source.textContent = sourceText;
        main.appendChild(source);
      }
      var title = document.createElement('span');
      title.className = 'recall-title';
      title.textContent = item.title;
      main.appendChild(title);
      var metaText = recallMeta(item);
      if (metaText) {
        var meta = document.createElement('span');
        meta.className = 'recall-meta';
        meta.textContent = metaText;
        main.appendChild(meta);
      }

      var enter = document.createElement('span');
      enter.className = 'recall-enter';
      enter.setAttribute('aria-hidden', 'true');
      enter.textContent = '查看 ›';

      btn.appendChild(rank);
      btn.appendChild(main);
      btn.appendChild(enter);
      list.appendChild(btn);

      // 弹窗内容模板：题目 + 对应的回答（文章里该题目的原文），由页面点击时克隆进弹窗
      var tpl = document.createElement('template');
      tpl.className = 'recall-tpl';
      var q = document.createElement('div');
      q.className = 'recall-q';
      q.textContent = item.title;
      tpl.content.appendChild(q);
      if (item.category_name || item.summary_title || item.summary_id) {
        var src = document.createElement('div');
        src.className = 'recall-source muted';
        var prefix = [];
        if (item.category_name) prefix.push('知识库：' + item.category_name);
        if (item.summary_id) {
          prefix.push('文章：');
          src.appendChild(document.createTextNode(prefix.join(' · ') + ' '));
          var srcLink = document.createElement('a');
          srcLink.href = '/summaries/' + item.summary_id;
          srcLink.textContent = item.summary_title || '查看原文';
          src.appendChild(srcLink);
        } else {
          prefix.push(item.summary_title ? '文章：《' + item.summary_title + '》' : '文章：未知');
          src.textContent = prefix.join(' · ');
        }
        tpl.content.appendChild(src);
      }
      if (item.content && String(item.content).trim()) {
        var ans = document.createElement('div');
        ans.className = 'recall-answer md';
        ans.innerHTML = recallMarkdown(item.content);
        tpl.content.appendChild(ans);
      } else {
        var empty = document.createElement('p');
        empty.className = 'muted';
        empty.textContent = '这条历史消息没有保存题目的原文回答。';
        tpl.content.appendChild(empty);
      }
      list.appendChild(tpl);
    });
    box.appendChild(list);
    return box;
  }

  form.addEventListener('submit', function (e) {
    e.preventDefault();
    var raw = input.value.trim();
    if (!raw || (composer && composer.busy())) return;
    var content = opts.compose ? opts.compose(raw) : raw;
    if (!content) return;
    if (empty) { empty.remove(); empty = null; }   // 空状态提示让位给第一轮对话
    setBusy(true);
    input.value = '';
    if (composer) composer.autosize();
    var finished = false;
    var ctrl = new AbortController();
    abortCtrl = ctrl;
    turnId = nbTurnId();
    var userDiv = bubble('user', content);   // 乐观上屏，失败时移除
    if (opts.onSent) opts.onSent(content);
    var stream = null;                       // 流式回答气泡（收到首段增量时创建）
    var recallEl = null;                     // 本次召回结果（大框 + 题目入口）
    // 计时器（opts.timer）：发送请求即开始统计，结果完全拿到（done）后停表，
    // 期间每 50ms 刷新一次已用时间，让用户直观感知这次召回耗时。
    var timerEl = null, timerIv = null, timerStart = 0, timerStopped = false;
    function timerNow() {
      return (window.performance && window.performance.now)
        ? window.performance.now() : Date.now();
    }
    function timerFmt(ms) { return (Math.max(0, ms) / 1000).toFixed(2) + 's'; }
    function startTurnTimer() {
      // opts.timer 可以是布尔值，也可以是函数：按本轮实际模式决定要不要计时
      if (!opts.timer) return;
      if (typeof opts.timer === 'function' && !opts.timer()) return;
      timerStart = timerNow();
      timerEl = document.createElement('div');
      timerEl.className = 'chat-timer running';
      timerEl.setAttribute('role', 'timer');
      timerEl.innerHTML = '<span class="timer-ico" aria-hidden="true">⏱</span>'
        + '<span class="timer-label">召回计时</span>'
        + '<span class="timer-value">0.00s</span>';
      log.appendChild(timerEl);
      timerIv = setInterval(function () {
        if (!timerEl || timerStopped) return;
        var v = timerEl.querySelector('.timer-value');
        if (v) v.textContent = timerFmt(timerNow() - timerStart);
      }, 50);
    }
    function stopTurnTimer() {
      if (!timerEl || timerStopped) return null;
      timerStopped = true;
      if (timerIv) { clearInterval(timerIv); timerIv = null; }
      var elapsed = timerNow() - timerStart;
      timerEl.classList.remove('running');
      timerEl.classList.add('done');
      var label = timerEl.querySelector('.timer-label');
      if (label) label.textContent = '召回耗时';
      var v = timerEl.querySelector('.timer-value');
      if (v) v.textContent = timerFmt(elapsed);
      return elapsed;
    }
    function dropTurnTimer() {
      if (timerIv) { clearInterval(timerIv); timerIv = null; }
      if (timerEl) { timerEl.remove(); timerEl = null; }
    }
    // 计时条放在这轮回复的最上面（先于「正在思考…」/ 召回结果 / 回答）
    startTurnTimer();
    var typing = hint('正在思考…');
    // 思考块：开了思考模式才会有 reasoning 事件；生成中展开，正文开始后收起
    var think = null, thinkBody = null, thinkMeta = null;

    function ensureThink() {
      if (think) return;
      think = document.createElement('details');
      think.className = 'think live';
      think.open = true;
      var sum = document.createElement('summary');
      var label = document.createElement('span');
      label.className = 'think-label';
      label.textContent = '思考中';
      thinkMeta = document.createElement('span');
      thinkMeta.className = 'think-meta';
      sum.appendChild(label);
      sum.appendChild(thinkMeta);
      think.appendChild(sum);
      thinkBody = document.createElement('div');
      thinkBody.className = 'think-body';
      think.appendChild(thinkBody);
      log.appendChild(think);
    }

    function finishThink() {
      if (!think || !think.open) return;
      think.open = false;
      var label = think.querySelector('.think-label');
      if (label) label.textContent = '思考过程';
      if (thinkMeta) {
        thinkMeta.textContent = (thinkBody ? thinkBody.textContent.length : 0) + ' 字 · 点击展开';
      }
    }

    var sendBody = {
      content: content,
      turn_id: turnId,
      thinking: thinkOn && canThink()
    };
    if (opts.payload) {
      try {
        var extra = opts.payload();
        if (extra && typeof extra === 'object') {
          for (var k in extra) if (Object.prototype.hasOwnProperty.call(extra, k)) {
            sendBody[k] = extra[k];
          }
        }
      } catch (_) {}
    }
    fetch(opts.sendUrl, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(sendBody),
      signal: ctrl.signal
    }).then(function (res) {
      // 表单校验类错误直接回 JSON，不是流
      if ((res.headers.get('content-type') || '').indexOf('application/json') !== -1) {
        return res.json().then(function (data) {
          throw new Error(data.error || '调用失败，请重试');
        });
      }
      var reader = res.body.getReader();
      var decoder = new TextDecoder();
      var buf = '';

      function handleFrame(frame) {
        var ev = 'message', dataStr = '';
        frame.split('\n').forEach(function (line) {
          if (line.indexOf('event:') === 0) ev = line.slice(6).trim();
          else if (line.indexOf('data:') === 0) dataStr += line.slice(5).trim();
        });
        if (!dataStr) return;
        var data;
        try { data = JSON.parse(dataStr); } catch (_) { return; }
        if (ev === 'status') {
          if (typing) typing.textContent = data.t || '正在检索…';
          else typing = hint(data.t || '正在检索…');
          log.scrollTop = log.scrollHeight;
        } else if (ev === 'recall') {
          if (typing) { typing.remove(); typing = null; }
          if (!recallEl) {
            recallEl = recallCard(data);
            if (recallEl) log.appendChild(recallEl);
          }
          log.scrollTop = log.scrollHeight;
        } else if (ev === 'reasoning') {
          if (typing) { typing.remove(); typing = null; }
          ensureThink();
          thinkBody.textContent += data.t;
          if (thinkMeta) thinkMeta.textContent = thinkBody.textContent.length + ' 字';
          log.scrollTop = log.scrollHeight;
        } else if (ev === 'delta') {
          if (typing) { typing.remove(); typing = null; }
          finishThink();      // 开始出正文就收起思考，避免一直占着屏幕
          if (!stream) stream = nbStreamBubble(log);
          stream.push(data.t);
        } else if (ev === 'done') {
          finished = true;
          stopTurnTimer();   // 结果完全拿到：停表，最终耗时定格在顶部计时条上
          if (typing) { typing.remove(); typing = null; }
          finishThink();
          if (!recallEl && data.recall && (data.recall.title || data.recall.items)) {
            recallEl = recallCard(data.recall);
            if (recallEl) log.appendChild(recallEl);
          }
          // 检索模式不展开正文：reply 为空时不建空气泡，只留上面的题目入口
          if (stream) stream.finish(data.reply);
          else if (data.reply) {
            stream = nbStreamBubble(log);
            stream.finish(data.reply);
          }
          if (stream && window.nbBillAttach && data.billing) window.nbBillAttach(stream.el, data.billing);
          if (data.question_saved && opts.savedHint) hint(opts.savedHint);
          if (data.usage) {
            if (opts.ctxUsage && opts.ctxUsage.nbSetUsage) opts.ctxUsage.nbSetUsage(data.usage);
            else nbCtxUpdate(data.usage);
          }
          if (opts.onDone) opts.onDone(data);
        } else if (ev === 'stopped') {
          ctrl.abort();      // 服务端已收尾，统一走停止后的清理
        } else if (ev === 'error') {
          throw new Error(data.error || '调用失败，请重试');
        }
      }

      function pump(readerResult) {
        if (readerResult.done) return;
        buf += decoder.decode(readerResult.value, { stream: true });
        var idx;
        while ((idx = buf.indexOf('\n\n')) !== -1) {
          handleFrame(buf.slice(0, idx));
          buf = buf.slice(idx + 2);
        }
        return reader.read().then(pump);
      }
      return reader.read().then(pump);
    }).catch(function (err) {
      if (finished) return;   // done 已处理，停止只是晚到的竞态
      var stopped = err && err.name === 'AbortError';
      if (typing) { typing.remove(); typing = null; }
      if (stopped) {
        // 停止：服务端已经把生成到的部分落库，界面保留问题与半截回答
        stopTurnTimer();
        finishThink();
        if (stream) stream.finish();
        hint('已停止生成');
        if (opts.onStopped) opts.onStopped();
        return;
      }
      // 失败：服务端已回滚本轮消息，移除乐观上屏的气泡，内容还回输入框
      dropTurnTimer();
      if (userDiv) userDiv.remove();
      if (recallEl) recallEl.remove();
      if (stream) stream.el.remove();
      if (think) think.remove();
      if (!input.value.trim()) {
        input.value = raw;
      }
      if (composer) composer.autosize();
      errorTip((err && err.message) || '网络异常，请重试');
      if (opts.onError) opts.onError();
    }).finally(function () {
      abortCtrl = null;
      turnId = '';
      setBusy(false);
      input.focus();
      log.scrollTop = log.scrollHeight;
    });
  });

  // 无感清空对话后的面板复位：清空日志并接管新的空状态提示块（下次发送时由这里移除）
  return {
    reset: function (nextEmpty) {
      log.innerHTML = '';
      empty = nextEmpty || null;
      if (empty) log.appendChild(empty);
      log.scrollTop = 0;
    },
    // 外部（如右键「问 AI」的预设）直接指定深度思考开关；状态记到本地，刷新后保持
    setThink: function (on) {
      if (!thinkBtn) return false;
      thinkOn = !!on;
      storeThink();
      syncThink();
      return true;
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

// ---------- 操作回执：右下角浮动提示 + 操作后保持原位 ----------
// 回执不再插在内容顶部（那样会把正文顶开一段，滚动位置也被顶回页面顶部），
// 改成 fixed 浮动栏（见 app.css 的 .toast-host）；这里再把操作前的滚动位置还回去，
// 这样「点一下 → 看到回执」整个过程视觉上是原地完成的。
(function () {
  var KEY = 'nb:scroll';

  function snapshot(kind) {
    try {
      sessionStorage.setItem(KEY, JSON.stringify({
        p: location.pathname,
        y: Math.round(window.scrollY || 0),
        t: Date.now(),
        kind: kind
      }));
    } catch (e) { /* 隐私模式下 sessionStorage 不可用，退化成原来的行为 */ }
  }

  // 站内操作基本都是 POST → 303 回原页，浏览器会从顶部重新开始，先记下当前位置
  document.addEventListener('submit', function () { snapshot('submit'); }, true);

  // 少数流程是 JS 跳转（例如 AI 评审跑完 location.href = redirect），离开前再记一次；
  // 已经由 submit 记过的（kind=submit）不要覆盖，那份语义更明确
  function snapshotOnLeave() {
    try {
      var prev = JSON.parse(sessionStorage.getItem(KEY) || 'null');
      if (prev && prev.p === location.pathname && prev.kind === 'submit'
          && Date.now() - (prev.t || 0) < 5000) return;
    } catch (e) { /* 读不到就照常记 */ }
    snapshot('leave');
  }
  window.addEventListener('beforeunload', snapshotOnLeave);
  window.addEventListener('pagehide', snapshotOnLeave);

  var toasts = document.querySelectorAll('.toast[data-toast]');

  // 还原位置：只对「同一个路径 + 刚发生的操作/带回了回执」生效，普通跳转不受影响
  var saved = null;
  try {
    var raw = sessionStorage.getItem(KEY);
    sessionStorage.removeItem(KEY);
    saved = raw ? JSON.parse(raw) : null;
  } catch (e) { saved = null; }
  if (saved && saved.p === location.pathname && Date.now() - (saved.t || 0) < 60000
      && (saved.kind === 'submit' || toasts.length) && saved.y > 0) {
    var target = saved.y;
    var restore = function () { window.scrollTo(0, target); };
    // 首帧先落位，再在布局长出来（图片 / 公式渲染完）之后补两次，避免停在半路
    restore();
    requestAnimationFrame(restore);
    window.addEventListener('load', function () { restore(); setTimeout(restore, 100); });
  }

  // 回执不打断操作：几秒后自动淡出，鼠标悬停时不收走，点一下也能立刻关掉
  function wireToast(el) {
    var isErr = el.classList.contains('toast-err');
    var life = (isErr ? 6000 : 3200) + Math.min(2600, (el.textContent || '').length * 40);
    var timer = null;
    var leaving = false;

    function dismiss() {
      if (leaving) return;
      leaving = true;
      el.classList.add('toast-out');
      setTimeout(function () { el.remove(); }, 200);
    }
    function start() { timer = setTimeout(dismiss, life); }

    el.addEventListener('click', function () { clearTimeout(timer); dismiss(); });
    el.addEventListener('mouseenter', function () { clearTimeout(timer); });
    el.addEventListener('mouseleave', function () { clearTimeout(timer); start(); });
    start();
  }
  toasts.forEach(wireToast);

  // 前端主动弹一条回执（不经过表单提交）：nbToast('ok', '已经是第一张了')。
  // 复用同一套样式和淡出规则，所以外观和停留时长跟服务端渲染的回执一致。
  window.nbToast = function (kind, text) {
    if (!text) return null;
    var host = document.querySelector('.toast-host');
    if (!host) {
      host = document.createElement('div');
      host.className = 'toast-host';
      document.body.appendChild(host);
    }
    var el = document.createElement('div');
    el.className = 'toast toast-' + (kind === 'err' ? 'err' : 'ok');
    el.setAttribute('data-toast', '');
    el.setAttribute('role', kind === 'err' ? 'alert' : 'status');
    el.textContent = text;
    host.appendChild(el);
    wireToast(el);
    return el;
  };

  // 「到头了」的按钮：位置固定保留、视觉弱化，但依然可点——点一下用回执说明
  // 已经是最前/最后一篇。比直接不渲染更好：按钮不跳动，用户也不会以为功能坏了。
  document.addEventListener('click', function (e) {
    var el = e.target && e.target.closest && e.target.closest('[data-edge-toast]');
    if (!el) return;
    e.preventDefault();
    window.nbToast('ok', el.getAttribute('data-edge-toast'));
  });
})();

// ---------- 分类卡片拖拽换位：题库 / 知识库 / 知识总结三个首页共用一套顺序 ----------
// 拖动中源卡片原地不动，鼠标最近的那张高亮，松手后两张互换位置；一松手就把
// 整串 id 提交给 /modules/reorder，三个首页下次打开都是这个顺序。
// 题库首页的「待解决最多」视图顺序是算出来的，回写会覆盖用户排好的 sort_order：
// 那种视图会给网格加 data-sort，值不是 manual 时整块逻辑只读（拖不动也不回写）。
(function () {
  window.nbCatGridSort = function (grid) {
    if (!grid) return;
    var locked = !!grid.dataset.sort && grid.dataset.sort !== 'manual';
    var dragged = null;
    var target = null;
    var before = '';

    function cardIds() {
      return Array.prototype.map.call(grid.querySelectorAll('.cat-card[data-id]'),
        function (c) { return c.dataset.id; });
    }

    function saveOrder() {
      fetch('/modules/reorder', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ids: cardIds().map(Number) })
      }).then(function (res) {
        if (!res.ok) location.reload();  // 保存失败时刷新回服务器上的顺序
      }).catch(function () { location.reload(); });
    }

    function setTarget(card) {
      if (target === card) return;
      if (target) target.classList.remove('drop-target');
      target = card;
      if (target) target.classList.add('drop-target');
    }

    grid.addEventListener('dragstart', function (e) {
      var card = e.target.closest('.cat-card');
      if (locked || !card || !card.dataset.id || card.classList.contains('editing')) {
        e.preventDefault();
        return;
      }
      dragged = card;
      target = null;
      before = cardIds().join(',');
      card.classList.add('dragging');
      e.dataTransfer.effectAllowed = 'move';
      try { e.dataTransfer.setData('text/plain', card.dataset.id); } catch (_) {}
    });

    grid.addEventListener('dragover', function (e) {
      if (!dragged) return;
      e.preventDefault();
      e.dataTransfer.dropEffect = 'move';
      // 悬停在「新建分类」上不算有效目标
      if (e.target.closest('.cat-new')) { setTarget(null); return; }
      // 高亮离鼠标中心最近的卡片，松手时与它互换
      var best = null, bestDist = Infinity;
      var cards = grid.querySelectorAll('.cat-card[data-id]:not(.dragging)');
      for (var i = 0; i < cards.length; i++) {
        var r = cards[i].getBoundingClientRect();
        var dx = e.clientX - (r.left + r.width / 2);
        var dy = e.clientY - (r.top + r.height / 2);
        var d = dx * dx + dy * dy;
        if (d < bestDist) { bestDist = d; best = cards[i]; }
      }
      setTarget(best);
    });

    grid.addEventListener('dragleave', function (e) {
      // 移出网格区域时取消高亮（进入子元素也会触发 dragleave，用 relatedTarget 过滤）
      if (dragged && !grid.contains(e.relatedTarget)) setTarget(null);
    });

    grid.addEventListener('drop', function (e) {
      e.preventDefault();
      if (locked) return;
      if (dragged && target && target !== dragged) {
        // 互换两张卡片的位置
        var aNext = dragged.nextSibling === target ? dragged : dragged.nextSibling;
        grid.insertBefore(dragged, target);
        grid.insertBefore(target, aNext);
        if (cardIds().join(',') !== before) saveOrder();
      }
    });

    grid.addEventListener('dragend', function () {
      if (!dragged) return;
      dragged.classList.remove('dragging');
      setTarget(null);
      dragged = null;
      target = null;
    });
  };
})();

// ---------- 删除确认：文案由服务端写在 data-confirm 上 ----------
// 删除题目 / 知识总结的确认措辞跟垃圾箱是否还有空位有关（满了就直接彻底删除），
// 服务端渲染成 data-confirm；标题里可能带引号，拼进内联 onsubmit 会把脚本拼坏，
// 所以统一在这里读属性、弹一次 confirm，取消就拦住提交。
(function () {
  document.addEventListener('submit', function (e) {
    var form = e.target;
    if (!form || !form.hasAttribute || !form.hasAttribute('data-confirm')) return;
    if (window.confirm(form.getAttribute('data-confirm'))) return;
    e.preventDefault();
    e.stopImmediatePropagation();
  }, true);
})();

// ---------- 提交锁：防连点重复提交 ----------
// 表单带 data-submit-lock 时，第一次提交就把提交按钮禁用并改文案，
// 后续连点直接忽略。服务端另有幂等兜底（图库按内容哈希去重），
// 这里只是省掉无谓的请求和「点了没反应」的错觉。
// 不用 disabled 的原因：disabled 的按钮不参与表单提交，且在部分浏览器里
// 会让 submit 事件的 submitter 变空；改用 aria-disabled + 拦截 click。
(function () {
  var locked = new WeakSet();

  document.addEventListener('submit', function (e) {
    var form = e.target;
    if (!form || !form.hasAttribute || !form.hasAttribute('data-submit-lock')) return;
    if (locked.has(form)) {
      e.preventDefault();
      e.stopImmediatePropagation();
      return;
    }
    locked.add(form);

    var btn = (e.submitter && e.submitter.form === form)
      ? e.submitter
      : form.querySelector('button[type="submit"], input[type="submit"]');
    if (!btn) return;

    var busyText = btn.getAttribute('data-busy-text');
    if (busyText) {
      btn.setAttribute('data-idle-text', btn.textContent);
      btn.textContent = busyText;
    }
    btn.setAttribute('aria-disabled', 'true');
    btn.classList.add('is-busy');

    // 表单被拦截（比如 data-confirm 点了取消）时把锁解开，否则用户再也点不动。
    // 下一轮任务里检查：如果 preventDefault 生效了，submit 事件之后不会再跳转，
    // 这里用微任务兜底还原。
    Promise.resolve().then(function () {
      if (e.defaultPrevented) unlock(form, btn);
    });
  }, true);

  document.addEventListener('click', function (e) {
    var btn = e.target && e.target.closest && e.target.closest('[aria-disabled="true"]');
    if (!btn || !btn.form) return;
    if (locked.has(btn.form)) {
      e.preventDefault();
      e.stopImmediatePropagation();
    }
  }, true);

  function unlock(form, btn) {
    locked.delete(form);
    var idle = btn.getAttribute('data-idle-text');
    if (idle !== null) {
      btn.textContent = idle;
      btn.removeAttribute('data-idle-text');
    }
    btn.removeAttribute('aria-disabled');
    btn.classList.remove('is-busy');
  }

  // 页面从往返缓存（bfcache）恢复时表单已经提交过，锁要解开，否则第二次上传点不动
  window.addEventListener('pageshow', function (e) {
    if (!e.persisted) return;
    document.querySelectorAll('form[data-submit-lock]').forEach(function (form) {
      var btn = form.querySelector('[aria-disabled="true"]');
      if (btn) unlock(form, btn);
    });
  });
})();

// ============ 生成弹层：一段长文本的流式生成（参考答案等） ============
// 和评审弹层（question_detail 里的多字段版）分开：这里只有一段正文 + 可选思考过程，
// 适合「一次调用只产出一段 Markdown」的能力。做法一致：POST 表单拿 SSE，
// delta 增量实时拼成 Markdown，reasoning 单独折叠，done 后整页跳转。
// opts：url / back / thinking / title / statusText / doneText / thinkKey
window.nbGenStream = function (opts) {
  var mask = document.createElement('div');
  mask.className = 'stream-mask';
  mask.innerHTML =
    '<div class="stream-panel card">' +
    '<div class="stream-head"><span class="stream-title">正在连接模型…</span><span class="stream-stat"></span></div>' +
    '<details class="think inline" data-sec="think" hidden>' +
      '<summary><span class="think-label">思考中</span><span class="think-meta"></span></summary>' +
      '<div class="think-body"></div>' +
    '</details>' +
    '<details class="fold stream-sec" data-sec="body" hidden>' +
      '<summary><span class="fold-label">' + (opts.label || '内容') + '</span><span class="fold-meta"></span></summary>' +
      '<div class="stream-text md"></div>' +
    '</details>' +
    '<div class="stream-err" hidden></div>' +
    '<div class="stream-foot"><button type="button" class="btn small ghost stream-close">关闭</button></div>' +
    '</div>';
  document.body.appendChild(mask);

  var panel = mask.querySelector('.stream-panel');
  var title = mask.querySelector('.stream-title');
  var stat = mask.querySelector('.stream-stat');
  var err = mask.querySelector('.stream-err');
  var thinkBox = mask.querySelector('[data-sec="think"]');
  var thinkBody = thinkBox.querySelector('.think-body');
  var thinkLabel = thinkBox.querySelector('.think-label');
  var thinkMeta = thinkBox.querySelector('.think-meta');
  var bodyBox = mask.querySelector('[data-sec="body"]');
  var bodyEl = bodyBox.querySelector('.stream-text');
  var bodyMeta = bodyBox.querySelector('.fold-meta');
  var raw = '';
  var done = false;
  var started = Date.now();
  var timer = setInterval(function () {
    var secs = Math.floor((Date.now() - started) / 1000);
    var thinkChars = thinkBody.textContent.length;
    stat.textContent = raw ? ('已接收 ' + raw.length + ' 字 · ' + secs + ' 秒')
      : (thinkChars ? ('思考 ' + thinkChars + ' 字 · ' + secs + ' 秒')
                    : ('已等待 ' + secs + ' 秒'));
  }, 500);

  function mdInto(el, text) {
    if (window.marked && window.marked.parse) {
      try { el.innerHTML = window.marked.parse(text); } catch (_) { el.textContent = text; }
      if (window.nbMath) window.nbMath.render(el);
    } else {
      el.textContent = text;
    }
  }

  var abort = new AbortController();
  mask.querySelector('.stream-close').addEventListener('click', function () {
    done = true;
    clearInterval(timer);
    abort.abort();
    mask.remove();
  });

  var body = new FormData();
  if (opts.back) body.append('back', opts.back);
  body.append('thinking', opts.thinking ? '1' : '0');

  fetch(opts.url, { method: 'POST', body: body, signal: abort.signal })
    .then(function (res) {
      // 表单校验类错误直接回 JSON，不是流
      if ((res.headers.get('content-type') || '').indexOf('application/json') !== -1) {
        return res.json().then(function (data) {
          throw new Error(data.error || '调用失败，请重试');
        });
      }
      var reader = res.body.getReader();
      var decoder = new TextDecoder();
      var buf = '';

      function handleFrame(frame) {
        var ev = 'message', dataStr = '';
        frame.split('\n').forEach(function (line) {
          if (line.indexOf('event:') === 0) ev = line.slice(6).trim();
          else if (line.indexOf('data:') === 0) dataStr += line.slice(5).trim();
        });
        if (!dataStr) return;
        var data;
        try { data = JSON.parse(dataStr); } catch (_) { return; }
        if (ev === 'status') {
          title.textContent = data.text || opts.statusText || '生成中…';
        } else if (ev === 'reasoning') {
          if (!raw) title.textContent = 'AI 正在思考…';
          thinkBox.hidden = false;
          thinkBody.textContent += data.t;
          thinkMeta.textContent = thinkBody.textContent.length + ' 字 · 点击展开';
          if (thinkBox.open) thinkBody.scrollTop = thinkBody.scrollHeight;
          else panel.scrollTop = panel.scrollHeight;
        } else if (ev === 'delta') {
          title.textContent = opts.statusText || '生成中…';
          if (!thinkBox.hidden) thinkLabel.textContent = '思考过程';
          raw += data.t;
          bodyBox.hidden = false;
          mdInto(bodyEl, raw);
          bodyMeta.textContent = raw.length + ' 字 · 点击展开';
          panel.scrollTop = panel.scrollHeight;
        } else if (ev === 'done') {
          done = true;
          clearInterval(timer);
          if (!thinkBox.hidden) thinkLabel.textContent = '思考过程';
          title.textContent = opts.doneText || '已保存，正在跳转…';
          stat.textContent = '';
          // AI 结果会整份覆盖内容，旧草稿必须丢弃，否则下次进编辑态会「恢复」回旧内容
          if (opts.form && window.nbDraftDrop) window.nbDraftDrop(opts.form);
          setTimeout(function () { location.href = data.redirect; }, 600);
        } else if (ev === 'error') {
          throw new Error(data.error || '调用失败，请重试');
        }
      }

      function pump(chunk) {
        if (chunk.done) return;
        buf += decoder.decode(chunk.value, { stream: true });
        var idx;
        while ((idx = buf.indexOf('\n\n')) !== -1) {
          handleFrame(buf.slice(0, idx));
          buf = buf.slice(idx + 2);
        }
        return reader.read().then(pump);
      }
      return reader.read().then(pump);
    })
    .catch(function (e) {
      // 关闭弹层是我们自己 abort 的，不算错误，不要再往已经移除的弹层里写
      if (done) return;
      done = true;
      clearInterval(timer);
      title.textContent = '生成失败';
      err.textContent = e && e.name === 'AbortError'
        ? '已取消，没有写入任何内容'
        : (e && e.message || '网络异常，请重试');
      err.hidden = false;
    });
};

// ============ 辩论弹层（评审 / 参考答案共用一套逻辑） ============
// DOM 在 templates/_macros.html 的 debate_panel / debate_records 里，按 prefix 生成 id；
// 这里按同一个 prefix 取元素、发 SSE、把结论追加到页面上的「辩论记录」区块。
// opts：
//   prefix        元素 id 前缀（评审 'debate'、参考答案 'refdebate'）
//   url           POST 地址（SSE）
//   qid           题目 id，用来区分「刷新回来自动重开弹层」的 sessionStorage 键
//   thinkKey      思考模式开关的 localStorage 键
//   changedLabel  记录徽标后半句（「已修改评审」/「已修改参考答案」）
//   changedNote / explainNote / rejectNote / noVerdictNote  状态栏文案
window.nbDebate = function (opts) {
  var p = opts.prefix;
  var byId = function (suffix) { return document.getElementById(p + (suffix || '')); };
  var openBtn = byId('-open');
  var mask = byId('-mask');
  if (!openBtn || !mask) return;

  var log = byId('-log');
  var form = byId('-form');
  var input = byId('-input');
  var sendBtn = byId('-send');
  var closeBtn = byId('-close');
  var stat = byId('-stat');
  var thinkBtn = byId('-think');
  var url = opts.url || openBtn.getAttribute('data-debate-url');
  var qid = opts.qid || openBtn.getAttribute('data-debate-qid');
  var storeKey = 'nb:debate-open:' + p + ':' + qid;
  var changedLabel = opts.changedLabel || '已修改';
  var VERDICT_CLASS = { explain: 'badge-mid', accept: 'badge-mastered', reject: 'badge-wrong' };
  var VERDICT_LABEL = {};
  try {
    VERDICT_LABEL = JSON.parse((byId('-verdicts') || {}).textContent || '{}');
  } catch (_) {}

  // 思考模式：按轮开关，状态记在本地（和问答页「深度思考」同一套约定），
  // 只影响这一轮辩论，不写进 AI 配置
  var thinkOn = false;
  try { thinkOn = localStorage.getItem(opts.thinkKey) === '1'; } catch (_) {}
  function syncThink() {
    if (!thinkBtn) return;
    thinkBtn.classList.toggle('on', thinkOn);
    thinkBtn.setAttribute('aria-pressed', thinkOn ? 'true' : 'false');
    thinkBtn.title = thinkOn
      ? '这一轮会先深度思考再下结论（点击关闭）；思考过程在回应上方折叠展示'
      : '开启后这一轮先深度思考再下结论（更慢、更费 token）；思考过程默认折叠';
  }
  if (thinkBtn) {
    thinkBtn.addEventListener('click', function () {
      thinkOn = !thinkOn;
      try { localStorage.setItem(opts.thinkKey, thinkOn ? '1' : '0'); } catch (_) {}
      syncThink();
      input.focus();
    });
  }
  syncThink();

  var abort = null;
  var painted = false;
  var chat = window.nbChatInput
    ? window.nbChatInput(form, input, sendBtn, function () { if (abort) abort.abort(); })
    : null;

  function setBusy(on) {
    if (chat) chat.setBusy(on);
    else sendBtn.disabled = !!on;
  }

  function mdInto(el, text) {
    if (window.marked && window.marked.parse) {
      try { el.innerHTML = window.marked.parse(text); } catch (_) { el.textContent = text; }
      if (window.nbMath) window.nbMath.render(el);
    } else {
      el.textContent = text;
    }
  }

  function makeItem(role) {
    var item = document.createElement('div');
    item.className = 'debate-item ' + role;
    var meta = document.createElement('div');
    meta.className = 'debate-meta';
    var who = document.createElement('span');
    who.className = 'debate-who';
    who.textContent = role === 'user' ? '我' : 'AI';
    meta.appendChild(who);
    item.appendChild(meta);
    var body = document.createElement('div');
    body.className = role === 'user' ? 'debate-text' : 'debate-body';
    item.appendChild(body);
    log.appendChild(item);
    log.scrollTop = log.scrollHeight;
    return { item: item, meta: meta, body: body };
  }

  // 思考块：和结论上方同一个 .fold 折叠块，插在回应正文上方。
  // 生成中展开、只更新摘要里的字数，开始出正文就收起。
  function makeThink(host, before, text) {
    var box = document.createElement('details');
    box.className = 'fold';
    box.open = !text;
    var sum = document.createElement('summary');
    var label = document.createElement('span');
    label.className = 'fold-label';
    label.textContent = text ? '思考过程' : '思考中';
    var meta = document.createElement('span');
    meta.className = 'fold-meta';
    meta.textContent = text ? text.length + ' 字 · 点击展开' : '';
    sum.appendChild(label);
    sum.appendChild(meta);
    box.appendChild(sum);
    var body = document.createElement('div');
    body.className = 'think-body';
    body.textContent = text || '';
    box.appendChild(body);
    if (before && before.parentNode === host) host.insertBefore(box, before);
    else host.appendChild(box);
    return { box: box, body: body, meta: meta, label: label };
  }

  function paintHistory() {
    if (painted) return;
    painted = true;
    var rows = [];
    try {
      rows = JSON.parse((byId('-history') || {}).textContent || '[]');
    } catch (_) {}
    rows.forEach(function (row) {
      var made = makeItem(row.role);
      if (row.verdict) {
        var badge = document.createElement('span');
        badge.className = 'badge ' + (VERDICT_CLASS[row.verdict] || 'badge-mid');
        badge.textContent = (VERDICT_LABEL[row.verdict] || row.verdict) +
                            (row.changed ? ' · ' + changedLabel : '');
        made.meta.appendChild(badge);
      }
      if (row.reasoning) makeThink(made.item, made.body, row.reasoning);
      if (row.role === 'user') made.body.textContent = row.content;
      else mdInto(made.body, row.content || '');
    });
    log.scrollTop = log.scrollHeight;
  }

  // 页面上的「辩论记录」区块：辩论完成后直接追加，省得刷新页面
  var recordsBox = byId('-records');
  var recordsList = byId('-list');
  var recordsCount = byId('-count');

  function appendRecord(row) {
    if (!recordsList || !row) return;
    var item = document.createElement('div');
    item.className = 'debate-item ' + row.role;
    var meta = document.createElement('div');
    meta.className = 'debate-meta';
    var who = document.createElement('span');
    who.className = 'debate-who';
    who.textContent = row.role === 'user' ? '我' : 'AI';
    meta.appendChild(who);
    if (row.verdict) {
      var badge = document.createElement('span');
      badge.className = 'badge ' + (VERDICT_CLASS[row.verdict] || 'badge-mid');
      badge.textContent = (VERDICT_LABEL[row.verdict] || row.verdict) +
                          (row.changed ? ' · ' + changedLabel : '');
      meta.appendChild(badge);
    }
    var time = document.createElement('span');
    time.className = 'muted';
    time.textContent = (row.created_at || '').slice(0, 16) +
                       (row.model ? ' · ' + row.model : '');
    meta.appendChild(time);
    item.appendChild(meta);
    var body = document.createElement('div');
    body.className = 'md';
    mdInto(body, row.content || '');
    item.appendChild(body);
    if (row.reasoning) makeThink(item, body, row.reasoning);
    recordsList.appendChild(item);
    if (recordsBox) recordsBox.hidden = false;
    if (recordsCount) {
      recordsCount.textContent = recordsList.querySelectorAll('.debate-item').length;
    }
  }

  function open() {
    paintHistory();
    mask.hidden = false;
    input.focus();
    log.scrollTop = log.scrollHeight;
  }

  function close() {
    if (abort) { abort.abort(); abort = null; }
    mask.hidden = true;
  }

  function fail(userItem, aiItem, message) {
    abort = null;
    setBusy(false);
    // 服务端这轮没落库（AI 报错 / 改写内容没通过校验 / 被取消），界面也一起撤掉
    if (userItem) userItem.remove();
    if (aiItem) aiItem.remove();
    var err = document.createElement('div');
    err.className = 'debate-err';
    err.textContent = message;
    log.appendChild(err);
    log.scrollTop = log.scrollHeight;
    stat.textContent = opts.noVerdictNote || '这一轮没有结论，内容没有被修改';
  }

  function send() {
    var text = input.value.trim();
    if (!text || abort) return;
    input.value = '';
    if (chat) chat.autosize();

    var user = makeItem('user');
    user.body.textContent = text;
    var ai = makeItem('assistant');
    // 正文气泡和思考块都按需创建：开了思考模式先出思考块，第一段正文到了再起气泡
    var bubble = null;
    var think = null;

    function ensureBubble() {
      if (!bubble && window.nbStreamBubble) bubble = window.nbStreamBubble(ai.body);
      return bubble;
    }
    function ensureThink() {
      if (!think) think = makeThink(ai.item, ai.body);
      return think;
    }
    function finishThink() {
      if (!think || !think.box.open) return;
      think.box.open = false;
      think.label.textContent = '思考过程';
      think.meta.textContent = think.body.textContent.length + ' 字 · 点击展开';
    }

    var ctrl = new AbortController();
    abort = ctrl;
    setBusy(true);
    stat.textContent = thinkOn ? 'AI 正在思考…' : 'AI 正在判断…';

    fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ content: text, thinking: thinkOn }),
      signal: ctrl.signal
    }).then(function (res) {
      // 校验类错误直接回 JSON，不是流
      if ((res.headers.get('content-type') || '').indexOf('application/json') !== -1) {
        return res.json().then(function (data) {
          throw new Error(data.error || '调用失败，请重试');
        });
      }
      var reader = res.body.getReader();
      var decoder = new TextDecoder();
      var buf = '';

      function handleFrame(frame) {
        var ev = 'message', dataStr = '';
        frame.split('\n').forEach(function (line) {
          if (line.indexOf('event:') === 0) ev = line.slice(6).trim();
          else if (line.indexOf('data:') === 0) dataStr += line.slice(5).trim();
        });
        if (!dataStr) return;
        var data;
        try { data = JSON.parse(dataStr); } catch (_) { return; }
        if (ev === 'reasoning') {
          var made = ensureThink();
          made.body.textContent += data.t;
          made.meta.textContent = made.body.textContent.length + ' 字';
          log.scrollTop = log.scrollHeight;
        } else if (ev === 'delta') {
          finishThink();          // 开始出正文就收起思考，避免一直占着屏幕
          var live = ensureBubble();
          if (live) live.push(data.t);
          else ai.body.textContent += data.t;
          log.scrollTop = log.scrollHeight;
        } else if (ev === 'done') {
          abort = null;
          setBusy(false);
          if (data.reasoning) ensureThink().body.textContent = data.reasoning;
          finishThink();
          var out = ensureBubble();
          if (out) out.finish(data.reply || '');
          else ai.body.textContent = data.reply || '';
          var badge = document.createElement('span');
          badge.className = 'badge ' + (VERDICT_CLASS[data.verdict] || 'badge-mid');
          badge.textContent = (data.verdict_label || data.verdict) +
                              (data.changed ? ' · ' + changedLabel : '');
          ai.meta.appendChild(badge);
          log.scrollTop = log.scrollHeight;
          // 这一轮服务端已落库：页面上的「辩论记录」同步追加，不用等刷新
          appendRecord({ role: 'user', content: text,
                         created_at: data.user_created_at || '' });
          appendRecord({ role: 'assistant', content: data.reply || '',
                         verdict: data.verdict, changed: data.changed,
                         model: data.model || '', created_at: data.created_at || '',
                         reasoning: data.reasoning || '' });
          if (data.changed) {
            stat.textContent = opts.changedNote || '内容已按你的质疑修改，页面即将刷新…';
            try { sessionStorage.setItem(storeKey, '1'); } catch (_) {}
            setTimeout(function () { location.reload(); }, 1200);
          } else {
            stat.textContent = data.verdict === 'reject'
              ? (opts.rejectNote || '质疑不成立，内容没有修改')
              : (opts.explainNote || '只是解释，内容没有修改');
          }
        } else if (ev === 'error') {
          throw new Error(data.error || '调用失败，请重试');
        }
      }

      function pump(chunk) {
        if (chunk.done) return;
        buf += decoder.decode(chunk.value, { stream: true });
        var idx;
        while ((idx = buf.indexOf('\n\n')) !== -1) {
          handleFrame(buf.slice(0, idx));
          buf = buf.slice(idx + 2);
        }
        return reader.read().then(pump);
      }
      return reader.read().then(pump);
    }).catch(function (err) {
      var message = err && err.name === 'AbortError'
        ? '已取消，这一轮没有保存'
        : (err && err.message || '网络异常，请重试');
      fail(user.item, ai.item, message);
    });
  }

  form.addEventListener('submit', function (e) {
    e.preventDefault();
    send();
  });
  openBtn.addEventListener('click', open);
  if (closeBtn) closeBtn.addEventListener('click', close);
  mask.addEventListener('click', function (e) { if (e.target === mask) close(); });
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape' && !mask.hidden) close();
  });

  // 改过内容会整页刷新：刷新回来自动把弹层再打开，历史记录已在页面里
  try {
    if (sessionStorage.getItem(storeKey)) {
      sessionStorage.removeItem(storeKey);
      open();
    }
  } catch (_) {}
};
