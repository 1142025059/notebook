/* 小说模块交互：
   1) 阅读器：字号 / 阅读背景 / 目录抽屉 / 顶部阅读进度，偏好存 localStorage；
   2) 导入书籍页：异步提交（POST JSON 立刻返回 job_id，随后跳到进度页轮询），
      出错时原地显示错误（如已有任务在跑时给出进度页链接）；
   3) 导入进度页 / 任务列表 / 顶部进行中横幅：每 500ms 轮询 status 刷新数字与进度条，
      任务进入终态后整页刷新渲染最终结果（侧栏红色角标也随之更新）。 */
(function () {
  var reader = document.querySelector('[data-reader]');
  if (reader) initReader(reader);
  document.querySelectorAll('[data-job-banner]').forEach(initJobBanner);
  var jobRoot = document.querySelector('[data-import-job]');
  if (jobRoot) initImportJob(jobRoot);
  var taskList = document.querySelector('[data-task-list]');
  if (taskList) initTaskList(taskList);
  var importForm = document.querySelector('[data-import-form]');
  if (importForm) initImportForm(importForm);
  initShelfDnD();
  initShelfDialog();

  var POLL_MS = 500;

  function fetchStatus(jobId) {
    return fetch('/novels/imports/' + jobId + '/status', {
      headers: { 'Accept': 'application/json' },
      cache: 'no-store'
    }).then(function (res) {
      if (!res.ok) throw new Error('HTTP ' + res.status);
      return res.json();
    });
  }

  function isActiveStatus(status) {
    return status === 'pending' || status === 'running';
  }

  function setText(root, selector, value) {
    var el = root.querySelector(selector);
    if (el && value !== undefined && value !== null) el.textContent = value;
  }

  function initReader(reader) {
    var content = reader.querySelector('.reader-content');
    var FONT_KEY = 'notebook.reader.font';
    var THEME_KEY = 'notebook.reader.theme';
    var FONT_DEFAULT = 19, FONT_MIN = 15, FONT_MAX = 26;
    var THEMES = [['paper', '纸张'], ['light', '浅色'], ['sepia', '护眼'], ['night', '夜间']];

    function load(key, fallback) {
      try { return localStorage.getItem(key) || fallback; } catch (e) { return fallback; }
    }
    function save(key, value) {
      try { localStorage.setItem(key, value); } catch (e) { /* 隐私模式下忽略 */ }
    }

    /* 字号 */
    var size = parseInt(load(FONT_KEY, ''), 10);
    if (!(size >= FONT_MIN && size <= FONT_MAX)) size = FONT_DEFAULT;
    function applyFont() {
      content.style.setProperty('--reader-fs', size + 'px');
    }
    applyFont();
    reader.querySelectorAll('[data-reader-font]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        var step = btn.getAttribute('data-reader-font') === 'inc' ? 1 : -1;
        size = Math.max(FONT_MIN, Math.min(FONT_MAX, size + step));
        applyFont();
        save(FONT_KEY, String(size));
      });
    });

    /* 阅读背景 */
    var themeBtn = reader.querySelector('[data-reader-theme]');
    var themeNames = {};
    THEMES.forEach(function (t) { themeNames[t[0]] = t[1]; });
    var theme = load(THEME_KEY, 'paper');
    if (!themeNames[theme]) theme = 'paper';
    function applyTheme() {
      reader.setAttribute('data-theme', theme);
      if (themeBtn) {
        themeBtn.textContent = themeNames[theme];
        themeBtn.title = '切换阅读背景（当前：' + themeNames[theme] + '）';
      }
    }
    applyTheme();
    if (themeBtn) {
      themeBtn.addEventListener('click', function () {
        var idx = THEMES.findIndex(function (t) { return t[0] === theme; });
        theme = THEMES[(idx + 1) % THEMES.length][0];
        applyTheme();
        save(THEME_KEY, theme);
      });
    }

    /* 目录抽屉 */
    var toc = reader.querySelector('.reader-toc');
    var tocOpenBtn = reader.querySelector('[data-reader-toc]');
    function setToc(open) {
      reader.classList.toggle('toc-open', open);
      if (tocOpenBtn) tocOpenBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
      if (open && toc) {
        var active = toc.querySelector('.reader-toc-item.active');
        if (active && active.scrollIntoView) active.scrollIntoView({ block: 'center' });
      }
    }
    if (tocOpenBtn) {
      tocOpenBtn.addEventListener('click', function () {
        setToc(!reader.classList.contains('toc-open'));
      });
    }
    reader.querySelectorAll('[data-reader-toc-close]').forEach(function (el) {
      el.addEventListener('click', function () { setToc(false); });
    });
    document.addEventListener('keydown', function (e) {
      if (e.key === 'Escape' && reader.classList.contains('toc-open')) setToc(false);
    });

    /* 顶部阅读进度 */
    var bar = reader.querySelector('[data-reader-progress]');
    function updateProgress() {
      if (!bar) return;
      var doc = document.documentElement;
      var max = Math.max(1, doc.scrollHeight - window.innerHeight);
      var ratio = Math.max(0, Math.min(1, window.scrollY / max));
      bar.style.width = (ratio * 100).toFixed(1) + '%';
    }
    updateProgress();
    window.addEventListener('scroll', updateProgress, { passive: true });
    window.addEventListener('resize', updateProgress);
  }

  /* 书架 / 导入页顶部的「正在导入」横幅：实时刷新数字，结束后重载页面更新角标和横幅 */
  function initJobBanner(banner) {
    var jobId = banner.getAttribute('data-job-banner');
    var status = banner.getAttribute('data-job-status');
    if (!jobId || !isActiveStatus(status)) return;
    var stopped = false;

    function poll() {
      fetchStatus(jobId).then(function (data) {
        if (!isActiveStatus(data.status)) {
          stopped = true;
          location.reload();
          return;
        }
        setText(banner, '[data-banner-done]', data.done);
        setText(banner, '[data-banner-total]', data.total || '…');
        setText(banner, '[data-banner-percent]', data.percent_text);
      }).catch(function () {
        /* 网络抖动或服务重载中：忽略，下一轮继续 */
      }).then(function () {
        if (!stopped) setTimeout(poll, POLL_MS);
      });
    }
    setTimeout(poll, POLL_MS);
  }

  /* 导入进度页 */
  function initImportJob(jobRoot) {
    var jobId = jobRoot.getAttribute('data-import-job');
    var status = jobRoot.getAttribute('data-job-status');
    if (!isActiveStatus(status)) return;
    var stopped = false;

    function poll() {
      fetchStatus(jobId).then(function (data) {
        if (!isActiveStatus(data.status)) {
          stopped = true;
          location.reload();
          return;
        }
        ['done', 'total', 'added', 'updated', 'skipped', 'failed'].forEach(function (key) {
          setText(jobRoot, '[data-job-' + key + ']', data[key]);
        });
        setText(jobRoot, '[data-job-percent]', data.percent_text + '%');
        var bar = jobRoot.querySelector('[data-job-progress]');
        if (bar) bar.style.width = data.percent + '%';
        var track = jobRoot.querySelector('[data-job-bar]');
        if (track) track.setAttribute('aria-valuenow', String(data.percent));
        var current = jobRoot.querySelector('[data-job-current]');
        if (current) {
          current.textContent = data.current_idx
            ? '正在处理：第 ' + data.current_idx + ' 章 · ' + data.current_title
            : (data.message || '准备中…');
        }
        setText(jobRoot, '[data-job-message]', data.message);
      }).catch(function () {
        /* 网络抖动或服务重载中：忽略，下一轮继续 */
      }).then(function () {
        if (!stopped) setTimeout(poll, POLL_MS);
      });
    }
    setTimeout(poll, POLL_MS);
  }

  /* 导入任务列表：只对进行中的那一行轮询，结束后整页刷新 */
  function initTaskList(root) {
    root.querySelectorAll('[data-task-row]').forEach(function (row) {
      var jobId = row.getAttribute('data-task-row');
      var stopped = false;

      function poll() {
        fetchStatus(jobId).then(function (data) {
          if (!isActiveStatus(data.status)) {
            stopped = true;
            location.reload();
            return;
          }
          setText(row, '[data-task-done]', data.done);
          setText(row, '[data-task-total]', data.total || '…');
          setText(row, '[data-task-added]', data.added);
          setText(row, '[data-task-updated]', data.updated);
          setText(row, '[data-task-skipped]', data.skipped);
          setText(row, '[data-task-failed]', data.failed);
          setText(row, '[data-task-percent]', data.percent_text + '%');
          var bar = row.querySelector('[data-task-progress]');
          if (bar) bar.style.width = data.percent + '%';
        }).catch(function () {
          /* 忽略，下一轮继续 */
        }).then(function () {
          if (!stopped) setTimeout(poll, POLL_MS);
        });
      }
      setTimeout(poll, POLL_MS);
    });
  }

  /* 导入书籍页：异步提交 */
  function initImportForm(form) {
    var errorBox = form.querySelector('[data-import-error]');
    var button = form.querySelector('button[type="submit"]');
    var radios = form.querySelectorAll('input[name="mode"]');

    function syncModeCards() {
      radios.forEach(function (radio) {
        var card = radio.closest('.import-mode-card');
        if (card) card.classList.toggle('is-active', radio.checked);
      });
    }
    radios.forEach(function (radio) { radio.addEventListener('change', syncModeCards); });

    function showError(message, jobUrl) {
      if (!errorBox) return;
      errorBox.textContent = message;
      if (jobUrl) {
        errorBox.appendChild(document.createTextNode(' '));
        var link = document.createElement('a');
        link.href = jobUrl;
        link.textContent = '查看正在进行中的任务 ›';
        errorBox.appendChild(link);
      }
      errorBox.hidden = false;
    }

    form.addEventListener('submit', function (event) {
      event.preventDefault();
      if (errorBox) {
        errorBox.hidden = true;
        errorBox.textContent = '';
      }
      if (!form.checkValidity()) {
        form.reportValidity();
        return;
      }
      var data = new FormData(form);
      var payload = {
        url: (data.get('url') || '').toString().trim(),
        mode: (data.get('mode') || 'skip').toString(),
        limit: (data.get('limit') || '').toString().trim()
      };
      if (!/^https?:\/\//i.test(payload.url)) {
        showError('链接需要以 http:// 或 https:// 开头');
        return;
      }
      var original = button ? button.textContent : '';
      if (button) {
        button.disabled = true;
        button.textContent = '提交中…';
      }
      fetch('/novels/imports', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
        body: JSON.stringify(payload)
      })
        .then(function (res) {
          return res.json().catch(function () { return {}; }).then(function (body) {
            if (!res.ok || !body.ok) {
              var err = new Error(body.error || ('HTTP ' + res.status));
              err.payload = body;
              throw err;
            }
            return body;
          });
        })
        .then(function (body) {
          location.href = body.page_url || ('/novels/imports/' + body.job_id);
        })
        .catch(function (err) {
          var body = err.payload || {};
          showError(body.error || '提交失败，请稍后再试', body.active_job_url);
          if (button) {
            button.disabled = false;
            button.textContent = original;
          }
        });
    });
  }

  /* 双层书架拖拽：把小说卡片拖到书架卡片 / 其他书架 / 未分类区，调用接口移动后刷新 */
  function initShelfDnD() {
    var cards = document.querySelectorAll('[data-novel-id]');
    var targets = document.querySelectorAll('[data-shelf-drop]');
    if (!cards.length || !targets.length) return;
    var draggedId = null;

    function clearTargets() {
      targets.forEach(function (t) { t.classList.remove('is-drop-target'); });
    }

    cards.forEach(function (card) {
      card.addEventListener('dragstart', function (e) {
        draggedId = card.getAttribute('data-novel-id');
        if (e.dataTransfer) {
          e.dataTransfer.effectAllowed = 'move';
          try { e.dataTransfer.setData('text/plain', draggedId); } catch (err) { /* 忽略 */ }
        }
        card.classList.add('is-dragging');
      });
      card.addEventListener('dragend', function () {
        card.classList.remove('is-dragging');
        draggedId = null;
        clearTargets();
      });
    });

    targets.forEach(function (target) {
      target.addEventListener('dragover', function (e) {
        if (!draggedId) return;
        e.preventDefault();
        if (e.dataTransfer) e.dataTransfer.dropEffect = 'move';
        target.classList.add('is-drop-target');
      });
      target.addEventListener('dragleave', function () {
        target.classList.remove('is-drop-target');
      });
      target.addEventListener('drop', function (e) {
        e.preventDefault();
        target.classList.remove('is-drop-target');
        var rawId = draggedId;
        if (!rawId && e.dataTransfer) {
          try { rawId = e.dataTransfer.getData('text/plain'); } catch (err) { rawId = ''; }
        }
        if (!rawId || !/^\d+$/.test(rawId)) return;
        var shelfRaw = target.getAttribute('data-shelf-drop') || '';
        var shelfId = /^\d+$/.test(shelfRaw) ? Number(shelfRaw) : null;
        moveNovelToShelf(rawId, shelfId, target);
      });
    });
  }

  function moveNovelToShelf(novelId, shelfId, target) {
    target.classList.add('is-busy');
    fetch('/novels/' + novelId + '/shelf', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
      body: JSON.stringify({ shelf_id: shelfId })
    })
      .then(function (res) {
        return res.json().catch(function () { return {}; }).then(function (body) {
          if (!res.ok || !body.ok) throw new Error(body.error || ('HTTP ' + res.status));
          return body;
        });
      })
      .then(function () { location.reload(); })
      .catch(function (err) {
        target.classList.remove('is-busy');
        window.alert('移动失败：' + (err.message || '请稍后再试'));
      });
  }

  /* 新建书架弹窗 */
  function initShelfDialog() {
    var dialog = document.querySelector('[data-shelf-dialog]');
    if (!dialog) return;
    document.querySelectorAll('[data-open-shelf-dialog]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        if (typeof dialog.showModal === 'function') dialog.showModal();
        else dialog.setAttribute('open', '');
        var input = dialog.querySelector('input[name="name"]');
        if (input) input.focus();
      });
    });
    document.querySelectorAll('[data-close-shelf-dialog]').forEach(function (btn) {
      btn.addEventListener('click', function () { dialog.close(); });
    });
    dialog.addEventListener('click', function (e) {
      if (e.target === dialog) dialog.close();
    });
  }
})();
