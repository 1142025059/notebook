/* 数学公式渲染（KaTeX）
 *
 * 服务端 markdown-it 只负责 Markdown 语法，AI 写出来的 $O(N)$、$N_{cpu}$ 会原样
 * 落进 HTML。这里在浏览器里再扫一遍，把 $...$ / $$...$$ 排成真正的公式。
 *
 * 几个刻意的取舍：
 *   · 只扫 .md / .md-bubble 这些 Markdown 内容容器，正文别处的 $ 不受影响；
 *   · 含中文（「$100 到 $200」）或纯数字（「$100」）的 $...$ 不当公式——
 *     中文技术笔记里 $ 也常是钱数和 shell 变量，误判会让整段变红；
 *   · 幂等：公式渲染完 $ 就被 KaTeX 吃掉了，重复调用只是多一次空扫。
 */
(function () {
  if (!window.renderMathInElement) return;

  var DELIMS = [
    { left: '$$', right: '$$', display: true },
    { left: '\\[', right: '\\]', display: true },
    { left: '$', right: '$', display: false },
    { left: '\\(', right: '\\)', display: false }
  ];

  // 中日韩文字与全角标点
  var CJK_RE = /[\u2e80-\u9fff\u3040-\u30ff\uff00-\uffef]/;
  // 纯数字（可带千分位 / 小数）：$100、$1,200.50
  var MONEY_RE = /^\s*\d[\d,.]*\s*$/;

  // 含中文、纯数字、或长得离谱的 $...$ 一律不按公式处理
  function isNotMath(src) {
    return CJK_RE.test(src) || MONEY_RE.test(src) || src.length > 300;
  }

  // 把「不像公式」的 $...$ 里的两个 $ 各自包进一个 <span>：auto-render 会把相邻的
  // 文本节点（splitText 切出来的也算）合并成一个再配对，只有元素边界能真正把它们隔开，
  // 被隔开后两边都只剩孤立的 $，就不会被当成公式。
  function isolateNonMath(node) {
    var text = node.nodeValue;
    var re = /\$([^$\n]{0,300})\$/g;
    var dollars = [];        // 要包起来的 $ 的位置
    var m;
    while ((m = re.exec(text)) !== null) {
      // $$ 块级公式（以及相邻 $ 构成的多余符号）不在这里判断，交给 KaTeX 自己配对
      if (!m[1].trim() || text[m.index - 1] === '$' || text[m.index + m[0].length] === '$') continue;
      if (!isNotMath(m[1])) continue;         // 真公式不动
      dollars.push(m.index, m.index + m[0].length - 1);
    }
    if (!dollars.length) return;

    var frag = document.createDocumentFragment();
    var pos = 0;
    dollars.forEach(function (i) {
      if (i > pos) frag.appendChild(document.createTextNode(text.slice(pos, i)));
      var dollar = document.createElement('span');
      dollar.className = 'math-literal';
      dollar.textContent = '$';
      frag.appendChild(dollar);
      pos = i + 1;
    });
    if (pos < text.length) frag.appendChild(document.createTextNode(text.slice(pos)));
    node.parentNode.replaceChild(frag, node);
  }

  function render(root) {
    if (!root || root.nodeType !== 1) return;

    var walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, null);
    var withDollar = [];
    var n;
    while ((n = walker.nextNode())) {
      if (n.nodeValue.indexOf('$') !== -1) withDollar.push(n);
    }
    withDollar.forEach(isolateNonMath);

    try {
      window.renderMathInElement(root, {
        delimiters: DELIMS,
        throwOnError: false,          // 单个公式写错只标红，不连累整块内容
        errorColor: '#c0392b',
        strict: 'ignore',
        ignoredTags: ['script', 'noscript', 'style', 'textarea', 'pre', 'code', 'option']
      });
    } catch (_) {
      /* 极端情况下保留原文，页面照常可用 */
    }
  }

  window.nbMath = { render: render };

  function renderAll() {
    document.querySelectorAll('.md, .md-bubble').forEach(render);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', renderAll);
  } else {
    renderAll();
  }
})();
