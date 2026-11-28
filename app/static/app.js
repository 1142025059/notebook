// 给带 data-md 的 textarea 挂载「左源码 / 右实时预览」的 Markdown 编辑器（Vditor sv 模式）：
// 左栏永远是原文，右栏随输入即时渲染 —— 不存在「要打了内容才渲染」和光标跳动的问题；
// 原 textarea 隐藏保留，表单提交逻辑不变。
(function () {
  if (typeof Vditor === 'undefined') return;

  // 只保留本地可用的工具：不依赖后端的上传 / 录音 / 导出；
  // 不放 edit-mode 切换按钮，统一保持分屏模式
  var TOOLBAR = [
    'headings', 'bold', 'italic', 'strike', '|',
    'list', 'ordered-list', 'check', '|',
    'quote', 'code', 'inline-code', 'table', '|',
    'undo', 'redo', '|', 'fullscreen'
  ];

  // 清理「只有井号的空标题行」：删光标题文字后的残留，没有意义还会污染保存内容
  function cleanMarkdown(text) {
    return text.replace(/^#{1,6}[ \t]*(?:\n|$)/gm, '');
  }

  document.querySelectorAll('textarea[data-md]').forEach(function (ta) {
    var mount = document.createElement('div');
    mount.className = 'vditor-mount';
    ta.insertAdjacentElement('afterend', mount);
    ta.hidden = true;

    var editor = new Vditor(mount, {
      cdn: '/static/vditor',
      lang: 'zh_CN',
      mode: 'sv',
      value: ta.value,
      cache: false,
      placeholder: ta.getAttribute('placeholder') || '',
      // sv 是左右分栏、各自滚动，需要固定高度；按 textarea 的 rows 撑出足够的编辑空间
      // （回答 rows=10 → 520px，标准回答 rows=8 → 452px，题干 rows=5 → 350px）
      height: Math.max(parseInt(ta.getAttribute('rows'), 10) || 10, 5) * 34 + 180,
      // delay 是预览重渲染的防抖，默认 1000ms 会让人觉得「渲染慢」；
      // actions: [] 去掉右侧预览上方的设备切换工具条（本应用用不上，还把两栏顶得不对齐）
      preview: { delay: 100, actions: [] },
      toolbar: TOOLBAR,
      input: function (value) { ta.value = value; },
      after: function () { ta.value = editor.getValue(); }
    });

    // input 回调在部分编辑路径不会触发，提交和失焦时强制同步，防止保存丢内容
    function syncToTextarea() {
      ta.value = cleanMarkdown(editor.getValue());
    }
    var form = ta.closest('form');
    if (form) form.addEventListener('submit', syncToTextarea, true);
    mount.addEventListener('focusout', function () {
      setTimeout(function () {
        if (!mount.contains(document.activeElement)) syncToTextarea();
      }, 0);
    });
  });
})();
