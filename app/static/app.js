// 给带 data-md 的 textarea 挂载语雀式「所见即所得」Markdown 编辑器（Vditor WYSIWYG 模式）：
// 输入 Markdown 语法立即变成排版效果；原 textarea 隐藏保留，表单提交逻辑不变。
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
      after: function () { ta.value = editor.getValue(); }
    });

    // Vditor 把 "- " 等转换成列表/标题后，光标会落到新块下方的空段落里，
    // 导致后续输入的内容跑出列表/标题（空块悬空残留）。这里检测到该场景时
    // 把光标放回新块内，让输入紧跟着继续。
    function isPlaceholderText(text) {
      return text === '' || text === '\u200B';
    }
    // 监听器挂在 mount 上（Vditor 3.x 的可编辑区 DOM 是异步建立的，构造后立刻查不到），
    // 编辑区的 input 事件会冒泡到这里
    mount.addEventListener('input', function () {
      setTimeout(function () {
        var sel = window.getSelection();
        if (!sel.rangeCount) return;
        var node = sel.getRangeAt(0).startContainer;
        var block = node.nodeType === Node.TEXT_NODE ? node.parentElement : node;
        if (!block || block.tagName !== 'P' || !isPlaceholderText(block.textContent)) return;
        var prev = block.previousElementSibling;
        if (!prev) return;
        var target = null;
        if ((prev.tagName === 'UL' || prev.tagName === 'OL') &&
            prev.children.length === 1 && isPlaceholderText(prev.firstElementChild.textContent)) {
          target = prev.firstElementChild;
        } else if (/^H[1-6]$/.test(prev.tagName) && isPlaceholderText(prev.textContent)) {
          target = prev;
        }
        if (!target) return;
        var range = document.createRange();
        range.selectNodeContents(target);
        range.collapse(false);
        sel.removeAllRanges();
        sel.addRange(range);
      }, 40);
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
