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

  document.querySelectorAll('textarea[data-md]').forEach(function (ta) {
    var mount = document.createElement('div');
    mount.className = 'vditor-mount';
    ta.insertAdjacentElement('afterend', mount);
    ta.hidden = true;

    var rows = parseInt(ta.getAttribute('rows'), 10) || 5;
    var editor = new Vditor(mount, {
      cdn: '/static/vditor',
      lang: 'zh_CN',
      mode: 'ir',
      value: ta.value,
      cache: false,
      placeholder: ta.getAttribute('placeholder') || '',
      height: Math.max(140, rows * 22 + 28),
      toolbar: TOOLBAR,
      input: function (value) { ta.value = value; },
      after: function () { ta.value = editor.getValue(); }
    });
  });
})();
