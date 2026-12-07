// 提示词生成器：勾选槽位片段 -> 实时拼出完整提示词。
//
// 拼装规则跟服务端 app/promptgen.py 的 build_prompt 保持一致：
//   * 按槽位在页面上的顺序（= slot.sort_order）依次拼；
//   * 单选槽位只取第一个选中的；
//   * 每个片段的 text 原样拼进去，片段之间用换行连接。
// 页面是服务端渲染的，槽位顺序已经正确，所以这里只需要按 DOM 顺序遍历。
//
// 生成方式分三种：i2i 图生图 / t2i 文生图 / i2v 动态图 GIF。槽位有两层归属：
//   * data-pg-medium：image 静态图 / video 动态图，先按媒介隔离；
//   * data-pg-mode：静态图内部再分 i2i / t2i / both。
// 只按 mode 过滤是不够的：静态图里 mode='both' 的槽位（构图、场景、风格…）
// 会在动态图页签里一起显示出来，而那套描述对 GIF 根本不适用。
// 所以必须先比 medium，再比 mode。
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
  var presetBtns = Array.prototype.slice.call(root.querySelectorAll('[data-pg-preset]'));
  var saveToggle = root.querySelector('[data-pg-save-toggle]');
  var saveForm = root.querySelector('[data-pg-save-form]');
  var saveCancel = root.querySelector('[data-pg-save-cancel]');
  // 只取 tab 按钮。槽位卡片上也带 data-pg-mode（i2i/t2i/both），
  // 如果按 [data-pg-mode] 全取，点卡片里的任何选项都会冒泡触发 applyMode，
  // 把当前方式改成卡片自己的 mode，另一种方式的槽位（比如「参考图用法」）就被藏掉了。
  var modeTabs = Array.prototype.slice.call(root.querySelectorAll('.pg-mode-tab[data-pg-mode]'));
  var modeHint = root.querySelector('[data-pg-mode-hint]');

  var currentMode = modeTabs.length ? modeTabs[0].getAttribute('data-pg-mode') : '';
  var currentMedium = modeTabs.length
    ? (modeTabs[0].getAttribute('data-pg-medium') || 'image')
    : 'image';

  // 记住上次复制的文本，复制失败时退回到选中 + execCommand。
  var lastText = '';

  // 第一次切到动态图页签时自动填微动组合，打开就是一段能直接用的提示词。
  // 只自动填一次：用户清空或改成动作组合后，切页签不会再被覆盖。
  var autoFilled = false;

  function slotMedium(slot) {
    return slot.getAttribute('data-pg-medium') || 'image';
  }

  // 当前方式下用得上的槽位。allSlots 保持页面顺序，切方式时不重排。
  // 先按媒介隔离，再按静态图内部的 mode 过滤。
  function visibleSlots() {
    if (!currentMode) return allSlots;
    return allSlots.filter(function (slot) {
      if (slotMedium(slot) !== currentMedium) return false;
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

  function applyMode(mode, medium) {
    currentMode = mode;
    currentMedium = medium || 'image';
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
    // 两个「一键组合」只对动态图有意义：微动 / 动作各一套推荐项。
    presetBtns.forEach(function (btn) { btn.hidden = mode !== 'i2v'; });

    if (mode === 'i2v' && !autoFilled) {
      var hasPick = visibleSlots().some(function (slot) {
        return !!slot.querySelector('[data-pg-input]:checked');
      });
      if (!hasPick) {
        autoFilled = true;
        var microBtn = root.querySelector('[data-pg-preset="micro"]');
        if (microBtn) microBtn.click();
      }
    }
    render();
  }

  modeTabs.forEach(function (tab) {
    tab.addEventListener('click', function () {
      applyMode(tab.getAttribute('data-pg-mode'),
                tab.getAttribute('data-pg-medium'));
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

  // 一键组合：服务端按片段名称标了 data-pg-default="micro" / "action" / "both"。
  // 点哪个按钮就勾哪一套，两套共用的片段（锁色、GIF 输出、四条禁止）标 both。
  // 单选槽位会自动替换；可选的辅助微动、环境动态不动。
  presetBtns.forEach(function (btn) {
    btn.addEventListener('click', function () {
      var preset = btn.getAttribute('data-pg-preset');
      visibleSlots().forEach(function (slot) {
        Array.prototype.forEach.call(
          slot.querySelectorAll('[data-pg-input][data-pg-default]'),
          function (input) {
            var p = input.getAttribute('data-pg-default');
            if (p === preset || p === 'both') input.checked = true;
          }
        );
      });
      render();
    });
  });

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

  applyMode(currentMode, currentMedium);
})();
