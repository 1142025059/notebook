// 提示词生成器：勾选槽位片段 -> 实时拼出完整提示词。
//
// 拼装规则跟服务端 app/promptgen.py 的 build_prompt 保持一致：
//   * 按槽位在页面上的顺序（= slot.sort_order）依次拼；
//   * 单选槽位只取第一个选中的；
//   * 每个片段的 text 原样拼进去，片段之间用换行连接。
// 页面是服务端渲染的，槽位顺序已经正确，所以这里只需要按 DOM 顺序遍历。
//
// 生成方式（mode）分两种：i2i 图生图 / t2i 文生图。槽位的 data-pg-mode 决定
// 它在哪种方式下显示（both 两种都显示）。切换方式时，属于另一种方式的槽位
// 会隐藏，它们的勾选也一并忽略——这样切回去时勾选还在。
(function () {
  'use strict';

  var root = document.querySelector('.pg-layout');
  if (!root) return;

  var allSlots = Array.prototype.slice.call(root.querySelectorAll('[data-pg-slot]'));
  var output = root.querySelector('[data-pg-output]');
  var countEl = root.querySelector('[data-pg-count]');
  var charsEl = root.querySelector('[data-pg-chars]');
  var missingEl = root.querySelector('[data-pg-missing]');
  var picksInput = root.querySelector('[data-pg-picks]');
  var copyBtn = root.querySelector('[data-pg-copy]');
  var clearBtn = root.querySelector('[data-pg-clear]');
  var presetBtn = root.querySelector('[data-pg-preset]');
  var saveToggle = root.querySelector('[data-pg-save-toggle]');
  var saveForm = root.querySelector('[data-pg-save-form]');
  var saveCancel = root.querySelector('[data-pg-save-cancel]');
  // 只取 tab 按钮。槽位卡片上也带 data-pg-mode（i2i/t2i/both），
  // 如果按 [data-pg-mode] 全取，点卡片里的任何选项都会冒泡触发 applyMode，
  // 把当前方式改成卡片自己的 mode，另一种方式的槽位（比如「参考图用法」）就被藏掉了。
  var modeTabs = Array.prototype.slice.call(root.querySelectorAll('.pg-mode-tab[data-pg-mode]'));
  var modeHint = root.querySelector('[data-pg-mode-hint]');

  var currentMode = modeTabs.length ? modeTabs[0].getAttribute('data-pg-mode') : '';

  // 记住上次复制的文本，复制失败时退回到选中 + execCommand。
  var lastText = '';

  // 当前方式下用得上的槽位。allSlots 保持页面顺序，切方式时不重排。
  function visibleSlots() {
    if (!currentMode) return allSlots;
    return allSlots.filter(function (slot) {
      var m = slot.getAttribute('data-pg-mode') || 'both';
      return m === 'both' || m === currentMode;
    });
  }

  function pickedOf(slot) {
    var multi = slot.getAttribute('data-pg-multi') === '1';
    var all = Array.prototype.slice.call(slot.querySelectorAll('[data-pg-input]:checked'));
    return multi ? all : all.slice(0, 1);
  }

  function build() {
    var lines = [];
    var missing = [];

    visibleSlots().forEach(function (slot) {
      var picked = pickedOf(slot);
      if (!picked.length) {
        if (slot.getAttribute('data-pg-required') === '1') {
          missing.push(slot.getAttribute('data-pg-label') || '');
        }
        return;
      }
      picked.forEach(function (input) {
        var text = (input.getAttribute('data-pg-text') || '').trim();
        if (text) lines.push(text);
      });
    });

    return { text: lines.join('\n'), missing: missing };
  }

  function pickedIds() {
    var ids = [];
    visibleSlots().forEach(function (slot) {
      pickedOf(slot).forEach(function (input) {
        var n = parseInt(input.value, 10);
        if (n > 0) ids.push(n);
      });
    });
    return ids;
  }

  function render() {
    var result = build();
    lastText = result.text;

    if (output) {
      output.value = result.text;
      // 自适应高度：内容变长时跟着长，但不设上限，避免长提示词被压在框里。
      output.style.height = 'auto';
      output.style.height = Math.max(240, output.scrollHeight + 2) + 'px';
    }

    if (countEl) {
      countEl.textContent = '已选 ' + pickedIds().length + ' 项';
    }
    if (charsEl) {
      charsEl.textContent = result.text.length + ' 字';
    }
    if (picksInput) {
      picksInput.value = JSON.stringify(pickedIds());
    }

    if (missingEl) {
      var names = result.missing.filter(Boolean);
      if (names.length) {
        missingEl.textContent = '还没勾必选槽位：' + names.join('、');
        missingEl.hidden = false;
      } else {
        missingEl.textContent = '';
        missingEl.hidden = true;
      }
    }
  }

  function applyMode(mode) {
    currentMode = mode;
    modeTabs.forEach(function (tab) {
      var on = tab.getAttribute('data-pg-mode') === mode;
      tab.classList.toggle('on', on);
      tab.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    // 只切槽位的显隐；勾选状态保留，切回去时还在。
    var visible = visibleSlots();
    allSlots.forEach(function (slot) {
      slot.hidden = visible.indexOf(slot) === -1;
    });
    if (modeHint && window.PG_MODE_HINTS) {
      modeHint.textContent = window.PG_MODE_HINTS[mode] || '';
    }
    // 「填入推荐组合」只对动态图有意义：动态图有 6 个必选槽位，一键勾推荐项。
    if (presetBtn) presetBtn.hidden = mode !== 'i2v';
    render();
  }

  modeTabs.forEach(function (tab) {
    tab.addEventListener('click', function () {
      applyMode(tab.getAttribute('data-pg-mode'));
    });
  });

  // 单选槽位里，radio 本身已经互斥；这里只是兜底——万一同一槽位被外部脚本
  // 勾了多个 checkbox 形式的单选，强制只留一个。
  function enforceSingle(input) {
    var slot = input.closest('[data-pg-slot]');
    if (!slot || slot.getAttribute('data-pg-multi') === '1') return;
    if (input.checked) {
      Array.prototype.forEach.call(slot.querySelectorAll('[data-pg-input]'), function (other) {
        if (other !== input) other.checked = false;
      });
    }
  }

  root.addEventListener('change', function (e) {
    var input = e.target;
    if (!input || !input.hasAttribute || !input.hasAttribute('data-pg-input')) return;
    enforceSingle(input);
    render();
  });

  if (clearBtn) {
    clearBtn.addEventListener('click', function () {
      visibleSlots().forEach(function (slot) {
        Array.prototype.forEach.call(slot.querySelectorAll('[data-pg-input]'), function (input) {
          input.checked = false;
        });
      });
      render();
    });
  }

  // 填入推荐组合：服务端在每个必选槽位里给推荐片段打了 data-pg-default。
  // 单选槽位只有一条，多选槽位（动态禁止项）会有多条，全部勾上。
  // 可选的辅助微动、环境动态留空，避免一上来就堆太多动作。
  if (presetBtn) {
    presetBtn.addEventListener('click', function () {
      visibleSlots().forEach(function (slot) {
        if (slot.getAttribute('data-pg-required') !== '1') return;
        Array.prototype.forEach.call(
          slot.querySelectorAll('[data-pg-input][data-pg-default]'),
          function (input) { input.checked = true; }
        );
      });
      render();
    });
  }

  if (copyBtn) {
    copyBtn.addEventListener('click', function () {
      if (!lastText) return;
      var done = function () {
        var old = copyBtn.textContent;
        copyBtn.textContent = '已复制';
        setTimeout(function () { copyBtn.textContent = old; }, 1400);
      };
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(lastText).then(done, function () { fallbackCopy(done); });
      } else {
        fallbackCopy(done);
      }
    });
  }

  function fallbackCopy(done) {
    if (!output) return;
    output.removeAttribute('readonly');
    output.select();
    var ok = false;
    try { ok = document.execCommand('copy'); } catch (err) { ok = false; }
    output.setAttribute('readonly', 'readonly');
    window.getSelection && window.getSelection().removeAllRanges();
    if (ok) done();
  }

  // 存为配方：点一下展开表单，提交前把当前勾选写进隐藏字段。
  if (saveToggle && saveForm) {
    saveToggle.addEventListener('click', function () {
      saveForm.hidden = !saveForm.hidden;
      if (!saveForm.hidden) {
        var first = saveForm.querySelector('input[name="name"]');
        if (first) first.focus();
      }
    });
  }
  if (saveCancel && saveForm) {
    saveCancel.addEventListener('click', function () { saveForm.hidden = true; });
  }
  if (saveForm) {
    saveForm.addEventListener('submit', function () {
      if (picksInput) picksInput.value = JSON.stringify(pickedIds());
    });
  }

  // 载入配方：把保存的片段 id 还原成勾选状态。片段被删掉的那几项忽略。
  // 配方里如果含有另一种方式专用的片段，载入后当前方式看不到它们，
  // 切过去才显示——勾选状态本身是保留的。
  Array.prototype.forEach.call(root.querySelectorAll('[data-pg-recipe]'), function (btn) {
    btn.addEventListener('click', function () {
      var raw = btn.getAttribute('data-pg-recipe') || '[]';
      var ids;
      try { ids = JSON.parse(raw); } catch (err) { ids = []; }
      if (!Array.isArray(ids)) ids = [];

      var wanted = {};
      ids.forEach(function (id) { wanted[String(id)] = true; });

      Array.prototype.forEach.call(root.querySelectorAll('[data-pg-input]'), function (input) {
        input.checked = !!wanted[String(input.value)];
      });
      render();
    });
  });

  applyMode(currentMode);
})();
