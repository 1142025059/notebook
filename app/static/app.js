// 给带 data-md 的 textarea 挂载语雀式「即时渲染」Markdown 编辑器（Vditor IR 模式）：
// 输入 Markdown 语法即时变成排版效果；原 textarea 隐藏保留，表单提交逻辑不变。
(function () {
  if (typeof Vditor === 'undefined') return;

  // 只保留本地可用的工具：不依赖后端的上传 / 录音 / 导出
  var TOOLBAR = [
    'headings', 'bold', 'italic', 'strike', '|',
    'list', 'ordered-list', 'check', '|',
    'quote', 'code', 'inline-code', 'table', '|',
    'undo', 'redo', '|', 'fullscreen', 'edit-mode'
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
      mode: 'wysiwyg',
      value: ta.value,
      cache: false,
      placeholder: ta.getAttribute('placeholder') || '',
      // 不设固定高度，编辑器随内容自动长高；minHeight 只是空态时的高度
      minHeight: 140,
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
