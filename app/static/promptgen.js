// 提示词生成器：勾选槽位片段 -> 实时拼出完整提示词。
//
// 拼装规则跟服务端 app/promptgen.py 的 build_prompt 保持一致：
//   * 按槽位在页面上的顺序（= slot.sort_order）依次拼；
//   * 单选槽位只取第一个选中的；
//   * 每个片段的 text 原样拼进去，片段之间用换行连接。
// 页面是服务端渲染的，槽位顺序已经正确，所以这里只需要按 DOM 顺序遍历。
//
// 生成方式分四种：i2i 图生图 / t2i 文生图 / i2v 动态图 GIF / wh40k 战锤 40K 模块。
// 槽位有三层归属：
//   * data-pg-module：'' 通用 / 'wh40k' 战锤专用，模块先隔一次——战锤模块自成一套，
//     不跟通用槽位混拼；
//   * data-pg-medium：image 静态图 / video 动态图，再按媒介隔离；
//   * data-pg-mode：静态图内部再分 i2i / t2i / both。
// 只按 mode 过滤是不够的：静态图里 mode='both' 的槽位（构图、场景、风格…）
// 会在动态图页签里一起显示出来，而那套描述对 GIF 根本不适用。
// 所以顺序是：先比 module，再比 medium，最后才比 mode。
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
  var currentModule = modeTabs.length
    ? (modeTabs[0].getAttribute('data-pg-module') || '')
    : '';

  // 记住上次复制的文本，复制失败时退回到选中 + execCommand。
  var lastText = '';

  function slotMedium(slot) {
    return slot.getAttribute('data-pg-medium') || 'image';
  }

  function slotModule(slot) {
    return slot.getAttribute('data-pg-module') || '';
  }

  // 当前方式下用得上的槽位。allSlots 保持页面顺序，切方式时不重排。
  // 先按模块隔离，再按媒介隔离，最后按静态图内部的 mode 过滤。
  function visibleSlots() {
    if (!currentMode) return allSlots;
    return allSlots.filter(function (slot) {
      if (slotModule(slot) !== currentModule) return false;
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

  // 联动归属：片段可以带 data-pg-tag，表示它只在某个归属被选中时才成立。
  // 战锤模块用它把兵种绑到阵营上——选兽人就只出兽人兵种，不会出现「灵能者」。
  // active 记着当前生效的 tag 和「提供这个 tag 的槽位」，但槽位本身靠模板上的
  // data-pg-tag-source 标记来豁免：阵营槽位是自己的过滤源，它自己的选项永远不能被
  // 自己过滤掉，否则选了兽人之后其他阵营的选项会全部消失，改都改不回来。
  function activeTag() {
    var found = { tag: '', slot: null, label: '' };
    visibleSlots().forEach(function (slot) {
      if (found.tag) return;
      pickedOf(slot).forEach(function (input) {
        if (found.tag) return;
        var tag = input.getAttribute('data-pg-tag') || '';
        if (!tag) return;
        var option = input.closest('[data-pg-option]');
        found = {
          tag: tag,
          slot: slot,
          label: option ? option.textContent.trim() : '',
        };
      });
    });
    return found;
  }

  function linkedOk(input, active) {
    var slot = input.closest('[data-pg-slot]');
    // 过滤源槽位（阵营）本身不受过滤，任何时候都要能改选。
    if (slot && slot.getAttribute('data-pg-tag-source') === '1') return true;
    var tag = input.getAttribute('data-pg-tag') || '';
    // 没有归属的片段永远显示；有归属的必须跟当前选中的归属一致。
    return !tag || tag === active.tag;
  }

  // 按联动结果显隐单个选项；一个槽位全被过滤掉时给一行说明，
  // 否则用户看到的是空槽位，不知道要先选阵营。
  function syncLinked(active) {
    visibleSlots().forEach(function (slot) {
      var shown = 0;
      Array.prototype.forEach.call(slot.querySelectorAll('[data-pg-input]'), function (input) {
        var ok = linkedOk(input, active);
        var option = input.closest('[data-pg-option]');
        if (option) option.hidden = !ok;
        if (ok) shown += 1;
      });
      var hint = slot.querySelector('[data-pg-linked-empty]');
      if (hint) {
        hint.hidden = shown > 0;
        hint.textContent = shown > 0
          ? ''
          : '这个槽位的内容取决于上面选的「阵营」，先选一个阵营，这里就会列出对应的兵种。';
      }
      // 把当前阵营写在选项上面：兵种和组织同名时（战斗修女会 / 战斗修女），
      // 有了这一行才看得出是上下级而不是重复。
      var source = slot.querySelector('[data-pg-linked-source]');
      if (source) {
        source.hidden = !active.tag;
        source.textContent = active.tag ? '当前阵营：' + active.label : '';
      }
    });
  }

  function build(active) {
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
        if (!linkedOk(input, active)) return;
        var text = (input.getAttribute('data-pg-text') || '').trim();
        if (text) lines.push(text);
      });
    });

    return { text: lines.join('\n'), missing: missing };
  }

  function pickedIds(active) {
    var ids = [];
    visibleSlots().forEach(function (slot) {
      pickedOf(slot).forEach(function (input) {
        if (!linkedOk(input, active)) return;
        var n = parseInt(input.value, 10);
        if (n > 0) ids.push(n);
      });
    });
    return ids;
  }

  function render() {
    var active = activeTag();
    syncLinked(active);

    var result = build(active);
    lastText = result.text;

    if (output) {
      output.value = result.text;
      // 自适应高度：内容变长时跟着长，但不设上限，避免长提示词被压在框里。
      output.style.height = 'auto';
      output.style.height = Math.max(240, output.scrollHeight + 2) + 'px';
    }

    if (countEl) {
      countEl.textContent = '已选 ' + pickedIds(active).length + ' 项';
    }
    if (charsEl) {
      charsEl.textContent = result.text.length + ' 字';
    }
    if (picksInput) {
      picksInput.value = JSON.stringify(pickedIds(active));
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

  function applyMode(mode, medium, module) {
    currentMode = mode;
    currentMedium = medium || 'image';
    currentModule = module || '';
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
    render();
  }

  modeTabs.forEach(function (tab) {
    tab.addEventListener('click', function () {
      applyMode(tab.getAttribute('data-pg-mode'),
                tab.getAttribute('data-pg-medium'),
                tab.getAttribute('data-pg-module'));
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

  applyMode(currentMode, currentMedium, currentModule);
})();
