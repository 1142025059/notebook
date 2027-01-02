/* 小说阅读器：字号 / 阅读背景 / 目录抽屉 / 顶部阅读进度。
   偏好存在 localStorage，只作用于 /novels/{id}/read/{idx} 页面。 */
(function () {
  var reader = document.querySelector('[data-reader]');
  if (!reader) return;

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
    if (themeBtn) themeBtn.textContent = themeNames[theme];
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
})();
