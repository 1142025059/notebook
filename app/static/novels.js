/* 小说模块交互：
   1) 阅读器：字号 / 阅读背景 / 目录抽屉 / 顶部阅读进度，偏好存 localStorage；
   2) 导入书籍页：异步提交（POST JSON 立刻返回 job_id，随后跳到进度页轮询），
      出错时原地显示错误（如已有任务在跑时给出进度页链接）；
   3) 导入任务页：未结束时每秒轮询 /novels/imports/{id}/status 刷新进度，
      进入终态后整页刷新渲染最终结果。 */
(function () {
  var reader = document.querySelector('[data-reader]');
  if (reader) initReader(reader);
  var jobRoot = document.querySelector('[data-import-job]');
  if (jobRoot) initImportJob(jobRoot);
  var importForm = document.querySelector('[data-import-form]');
  if (importForm) initImportForm(importForm);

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

  function initImportJob(jobRoot) {
    var jobId = jobRoot.getAttribute('data-import-job');
    var status = jobRoot.getAttribute('data-job-status');
    if (status !== 'pending' && status !== 'running') return;

    var stopped = false;
    function field(name) { return jobRoot.querySelector('[data-job-' + name + ']'); }
    function setField(name, value) {
      var el = field(name);
      if (el && value !== undefined && value !== null) el.textContent = value;
    }

    function poll() {
      fetch('/novels/imports/' + jobId + '/status', {
        headers: { 'Accept': 'application/json' },
        cache: 'no-store'
      })
        .then(function (res) {
          if (!res.ok) throw new Error('HTTP ' + res.status);
          return res.json();
        })
        .then(function (data) {
          if (data.status !== 'pending' && data.status !== 'running') {
            stopped = true;
            location.reload();
            return;
          }
          setField('done', data.done);
          setField('total', data.total);
          setField('added', data.added);
          setField('updated', data.updated);
          setField('skipped', data.skipped);
          setField('failed', data.failed);
          setField('percent', data.percent + '%');
          var bar = field('progress');
          if (bar) bar.style.width = data.percent + '%';
          var track = field('bar');
          if (track) track.setAttribute('aria-valuenow', String(data.percent));
          var current = field('current');
          if (current) {
            current.textContent = data.current_idx
              ? '正在处理：第 ' + data.current_idx + ' 章 · ' + data.current_title
              : (data.message || '准备中…');
          }
          var message = field('message');
          if (message && data.message) message.textContent = data.message;
        })
        .catch(function () { /* 网络抖动不打断页面，下一次继续 */ })
        .then(function () {
          if (!stopped) setTimeout(poll, 1000);
        });
    }
    setTimeout(poll, 700);
  }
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
        mode: (data.get('mode') || 'skip').toString()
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
})();
