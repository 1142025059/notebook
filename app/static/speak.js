/* ============================================================
   语音播报（参考答案「朗读」）
   ------------------------------------------------------------
   整篇一条音轨，可以拖动、可以跳段：
   - 合成走「一次性」：服务端把整篇按自然段逐段合成，拼成一个 mp3 落盘；
     之后同一份答案、同一个音色再听，直接复用这个文件（命中缓存 0 秒）。
   - 前端只拿一个 URL，进度、拖动、续播都由这一个 <audio> 负责；
   - 段落信息（每段字符数）另外返回，按字数比例算出各段起始时间，
     用来在进度条上打刻度、在下面列可点的段落胶囊。
   - 浏览器引擎是另一条路：speechSynthesis 拿不到真实时长，进度退化成「第 N / M 段」。
   ============================================================ */
(function () {
  // 页面上有三个地方能播（题目 / 我的回答 / 参考答案），同时响会叠音
  var activeSpeaker = null;
  var RATE_SPEED = { '-30%': 0.7, '-15%': 0.85, '+0%': 1, '+20%': 1.2, '+50%': 1.5 };
  var BLOCK_LIMIT = 500;   // 一块的字符上限：低于后端 600 的硬上限，保证一块就是一段 mp3

  /* ---------- 文本清洗：把 Markdown 变成「适合听」的中文，并保住自然段 ---------- */

  function mathToSpeech(formula) {
    var t = String(formula || '');
    t = t.replace(/\\frac\{([^{}]*)\}\{([^{}]*)\}/g, '$2 分之 $1');
    t = t.replace(/\\sqrt\{([^{}]*)\}/g, '根号 $1');
    t = t.replace(/\\[a-zA-Z]+/g, ' ');
    t = t.replace(/[{}^_$\\]/g, ' ');
    return ' ' + t.replace(/\s+/g, ' ').trim() + ' ';
  }

  function cleanMarkdown(md) {
    var s = String(md || '');
    // 代码块：两行以内照念，更长的只提示「见原文」——逐字符念 SQL 没有意义
    s = s.replace(/```[\w+#.\-]*\n([\s\S]*?)```/g, function (_, code) {
      var lines = String(code).split('\n').filter(function (l) { return l.trim(); });
      if (lines.length && lines.length <= 2) return '\n\n' + lines.join('；') + '。\n\n';
      return '\n\n这里有一段代码，见原文。\n\n';
    });
    s = s.replace(/~~~[\s\S]*?~~~/g, '\n\n这里有一段代码，见原文。\n\n');
    // 表格：分隔行丢掉，数据行按「，」连成一句（整张表算一段）
    s = s.split('\n').map(function (line) {
      if (line.indexOf('|') === -1) return line;
      if (/^\s*\|?[\s:|-]*\|[\s:|-]*$/.test(line)) return '';
      if (/^\s*\|.*\|\s*$/.test(line)) {
        var cells = line.replace(/^\s*\|/, '').replace(/\|\s*$/, '').split('|')
          .map(function (c) { return c.trim(); })
          .filter(function (c) { return c && !/^:?-{2,}:?$/.test(c); });
        return cells.length ? cells.join('，') + '。' : '';
      }
      return line;
    }).join('\n');
    s = s.replace(/!\[[^\]]*\]\([^)]*\)/g, '');
    s = s.replace(/\[([^\]]+)\]\([^)]*\)/g, '$1');
    s = s.replace(/`([^`]+)`/g, '$1');
    s = s.replace(/\$\$([\s\S]*?)\$\$/g, function (_, f) { return mathToSpeech(f); });
    s = s.replace(/\$([^$\n]+)\$/g, function (_, f) { return mathToSpeech(f); });
    s = s.replace(/^\s{0,3}#{1,6}\s*/gm, '');
    s = s.replace(/^\s{0,3}>\s?/gm, '');
    s = s.replace(/^\s*([-*_])\s*\1\s*\1[\s\-*_]*$/gm, '');
    s = s.replace(/\*\*([^*]+)\*\*/g, '$1').replace(/\*([^*\n]+)\*/g, '$1');
    s = s.replace(/__([^_]+)__/g, '$1').replace(/(^|\s)_([^_\n]+)_(\s|$)/g, '$1$2$3');
    s = s.replace(/^\s*[-*+]\s+/gm, '');
    s = s.replace(/^\s*\d+[.、)]\s+/gm, '');
    s = s.replace(/[ \t]+/g, ' ');
    s = s.replace(/\n{3,}/g, '\n\n');
    return s.trim();
  }

  function splitSentences(text, maxLen) {
    maxLen = maxLen || 200;
    var raw = String(text || '').match(/[^。！？!?；;\n]+[。！？!?；;\n]?/g) || [];
    var out = [];
    raw.forEach(function (piece) {
      var s = piece.trim();
      if (!s || /^[。！？!?；;，,、\s]+$/.test(s)) return;
      if (s.length > maxLen) {
        (s.match(/[^，,、]+[，,、]?/g) || [s]).forEach(function (x) {
          x = x.trim();
          if (x) out.push(x);
        });
        return;
      }
      var last = out.length ? out[out.length - 1] : '';
      if (last && last.length < 12 && last.length + s.length <= maxLen) out[out.length - 1] = last + s;
      else out.push(s);
    });
    return out;
  }

  /* ---------- 分块：自然段优先，超长段按句攒到上限 ---------- */

  function blockTitle(text) {
    var t = String(text || '').replace(/^[#>\-\s]+/, '');
    t = t.split(/[。！？!?；;\n]/)[0].trim().replace(/^\d+[.、)]\s*/, '');
    if (!t) t = String(text || '').slice(0, 16);
    return t.length > 16 ? t.slice(0, 16) + '…' : t;
  }

  function splitBlocks(text, limit) {
    limit = limit || BLOCK_LIMIT;
    var blocks = [];
    String(text || '').split(/\n{2,}/).forEach(function (para) {
      var p = para.trim();
      if (!p || !/[\u4e00-\u9fa5a-zA-Z0-9]/.test(p)) return;
      if (p.length <= limit) { blocks.push(p); return; }
      var buf = '';
      splitSentences(p).forEach(function (sent) {
        if (buf && buf.length + sent.length > limit) { blocks.push(buf); buf = ''; }
        buf += sent;
      });
      if (buf) blocks.push(buf);
    });
    return blocks;
  }

  /* ---------- 浏览器音色：按可用性打分自动挑 ---------- */

  function shortVoiceName(name) {
    return String(name || '')
      .replace(/^Microsoft\s+/, '')
      .replace(/\s*-\s*(Chinese|English|Cantonese|Taiwanese).*$/i, '')
      .replace(/\s*\(Natural\)/i, '')
      .replace(/\s+Online/i, '')
      .trim();
  }

  function scoreVoice(v) {
    var n = (v && v.name) || '';
    var lang = (v && v.lang) || '';
    if (/Xiaoxiao/i.test(n) && /Natural/i.test(n)) return 100;
    if (/Natural/i.test(n) && /zh[-_]CN/i.test(lang)) return 92;
    if (/Yunyang|Yunxi|Yunjian|Yunxia|Xiaoyi/i.test(n) && /Natural/i.test(n)) return 88;
    if (/Natural/i.test(n)) return 78;
    if (/Google/i.test(n) && /zh[-_]CN/i.test(lang)) return 70;
    if (/Huihui/i.test(n)) return 45;
    return 30;
  }

  function pickBrowserVoice() {
    if (!('speechSynthesis' in window)) return null;
    var all = window.speechSynthesis.getVoices() || [];
    var zh = all.filter(function (v) { return /^zh/i.test(v.lang || ''); });
    if (!zh.length) return null;
    zh.sort(function (a, b) { return scoreVoice(b) - scoreVoice(a); });
    return zh[0];
  }

  /* ---------- 合成：SSE 推进度，最后一次给整篇 URL ---------- */

  function streamBuild(engine, texts, voice, rate, onProgress, onReady, onErr) {
    var settled = false;
    fetch('/tts/build', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ engine: engine, texts: texts, voice: voice, rate: rate })
    }).then(function (res) {
      if (!res.ok) {
        return res.text().then(function (body) {
          var msg = '合成失败（' + res.status + '）';
          try {
            var data = JSON.parse(body);
            msg = data.detail || data.error || msg;
          } catch (_) {}
          throw new Error(msg);
        });
      }
      var reader = res.body.getReader();
      var decoder = new TextDecoder();
      var buf = '';
      function handle(frame) {
        var ev = 'message', data = '';
        frame.split('\n').forEach(function (line) {
          if (line.indexOf('event:') === 0) ev = line.slice(6).trim();
          else if (line.indexOf('data:') === 0) data += line.slice(5).trim();
        });
        if (!data) return;
        var obj;
        try { obj = JSON.parse(data); } catch (_) { return; }
        if (ev === 'progress') onProgress(obj);
        else if (ev === 'ready') { settled = true; onReady(obj); }
        else if (ev === 'error') { settled = true; onErr(new Error(obj.error || '合成失败')); }
      }
      function pump(chunk) {
        if (chunk.done) {
          if (!settled) onErr(new Error('合成中断，请重试'));
          return;
        }
        buf += decoder.decode(chunk.value, { stream: true });
        var idx;
        while ((idx = buf.indexOf('\n\n')) !== -1) {
          handle(buf.slice(0, idx));
          buf = buf.slice(idx + 2);
        }
        return reader.read().then(pump);
      }
      return reader.read().then(pump);
    }).catch(function (err) {
      if (!settled) { settled = true; onErr(err); }
    });
  }

  /* ---------- 时间格式 ---------- */

  function fmtTime(sec) {
    sec = Math.max(0, Math.round(sec || 0));
    var m = Math.floor(sec / 60);
    var s = sec % 60;
    return (m < 10 ? '0' : '') + m + ':' + (s < 10 ? '0' : '') + s;
  }

  /* ---------- 播放器 ---------- */

  function make(root) {
    var bar = root.querySelector('[data-speak-bar]');
    if (!bar) return null;
    var api = null;   // 函数声明会提升，这里先留个引用位

    var timeEl = bar.querySelector('[data-speak-time]');
    var nowEl = bar.querySelector('[data-speak-now]');
    var trackEl = bar.querySelector('[data-speak-track]');
    var fillEl = bar.querySelector('[data-speak-fill]');
    var marksEl = bar.querySelector('[data-speak-marks]');
    var toggleEl = bar.querySelector('[data-speak-toggle]');
    var voiceEl = bar.querySelector('[data-speak-voice]');
    var rateEl = bar.querySelector('[data-speak-rate]');
    var engineEl = bar.querySelector('[data-speak-engine]');

    // 播放条上的选择优先于「AI 配置」里的默认值：听的时候最常调的就是引擎和语速
    try {
      var savedEngine = localStorage.getItem('nb:tts:engine');
      if (savedEngine && engineEl) engineEl.value = savedEngine;
      var savedRate = localStorage.getItem('nb:tts:rate');
      if (savedRate && rateEl) rateEl.value = savedRate;
    } catch (_) {}

    var audio = new Audio();
    audio.preload = 'auto';

    var st = {
      blocks: [],        // { text, title, chars, start, share }
      ready: false,      // 整篇音频已就绪
      url: '',
      duration: 0,
      chars: 0,
      loading: false,
      buildSeq: 0,     // 合成请求代号：换引擎后旧请求直接作废
      playing: false,
      paused: false,
      active: -1,        // 当前段（浏览器引擎用它，服务端引擎按时间反查）
      engine: engineEl ? engineEl.value : 'auto',
      engineActive: '',
      voice: root.getAttribute('data-speech-voice') || 'zh-CN-XiaoxiaoNeural',
      voiceLabel: root.getAttribute('data-speech-voice-label') || '',
      qwenVoice: root.getAttribute('data-speech-qwen-voice') || 'Cherry',
      qwenLabel: root.getAttribute('data-speech-qwen-label') || '',
      rate: rateEl ? rateEl.value : '+0%',
      browserVoice: null,
      raf: 0
    };

    function speed() { return RATE_SPEED[st.rate] || 1; }

    function claim() {
      if (activeSpeaker && activeSpeaker !== api) {
        try { activeSpeaker.stop(); } catch (_) {}
      }
      activeSpeaker = api;
    }

    function note(text, isErr) {
      if (!nowEl) return;
      nowEl.textContent = text || '';
      nowEl.classList.toggle('bad', !!isErr);
    }

    /* --- 分块 + 段落时间点 --- */

    function ensureBlocks() {
      if (st.blocks.length) return true;
      var raw = root.getAttribute('data-speech') || '';
      var question = root.getAttribute('data-speech-question') || '';
      var list = [];
      if (question) list.push('题目：' + cleanMarkdown(question).replace(/\n+/g, ' '));
      list = list.concat(splitBlocks(cleanMarkdown(raw)));
      st.blocks = list.map(function (text) {
        return { text: text, title: blockTitle(text), chars: text.length, start: 0, share: 0 };
      });
      if (!st.blocks.length) {
        note('这段答案里没有可朗读的文字', true);
        return false;
      }
      st.chars = st.blocks.reduce(function (acc, b) { return acc + b.chars; }, 0);
      return true;
    }

    // 段落起始时间按字数比例摊：同一音色同一语速，字数与时长大致成正比，
    // 标点停顿带来的误差在半秒量级，用来标刻度和跳段足够
    function computeStarts() {
      if (!st.duration) return;
      var acc = 0;
      st.blocks.forEach(function (b) {
        b.start = st.duration * (acc / st.chars);
        acc += b.chars;
        b.share = st.duration * (b.chars / st.chars);
      });
    }

    function blockAt(t) {
      for (var i = st.blocks.length - 1; i >= 0; i--) {
        if (t >= st.blocks[i].start) return i;
      }
      return 0;
    }

    /* --- 绘制 --- */

    function paintMarks() {
      if (!marksEl) return;
      marksEl.innerHTML = '';
      if (!st.duration || st.engineActive !== 'edge') return;
      st.blocks.forEach(function (b, i) {
        if (i === 0) return;
        var u = document.createElement('u');
        u.style.left = (b.start / st.duration * 100) + '%';
        u.title = b.title;
        marksEl.appendChild(u);
      });
    }

    function paint() {
      var isBrowser = st.engineActive === 'browser';
      if (timeEl) {
        if (!st.blocks.length) timeEl.textContent = '00:00 / 00:00';
        else if (isBrowser) timeEl.textContent = Math.max(st.active + 1, 0) + ' / ' + st.blocks.length;
        else timeEl.textContent = fmtTime(audio.currentTime) + ' / ' + fmtTime(st.duration);
      }
      if (fillEl) {
        var ratio;
        if (isBrowser) ratio = st.blocks.length ? Math.max(st.active, 0) / st.blocks.length : 0;
        else ratio = st.duration ? audio.currentTime / st.duration : 0;
        fillEl.style.width = Math.max(0, Math.min(1, ratio)) * 100 + '%';
      }
      if (toggleEl) {
        var idle = st.paused || !st.playing;
        toggleEl.textContent = idle ? '▶' : '❚❚';
        toggleEl.title = idle ? '播放' : '暂停';
      }
      if (voiceEl) {
        if (isBrowser) {
          voiceEl.textContent = st.browserVoice
            ? shortVoiceName(st.browserVoice.name) + ' · ' + (st.browserVoice.localService ? '本地' : '在线')
            : '';
        } else if (st.engineActive === 'qwen') {
          voiceEl.textContent = (st.qwenLabel || st.qwenVoice) + ' · qwen';
        } else if (st.engineActive === 'edge') {
          voiceEl.textContent = (st.voiceLabel || st.voice) + ' · edge';
        } else {
          voiceEl.textContent = '';
        }
      }
    }

    /* --- 整篇合成 --- */

    function build() {
      if (st.loading || st.ready) return;
      var seq = ++st.buildSeq;
      st.loading = true;
      st.playing = true;
      st.paused = false;
      note('正在合成语音…');
      paint();
      var texts = st.blocks.map(function (b) { return b.text; });
      var voice = st.engineActive === 'qwen' ? st.qwenVoice : st.voice;
      streamBuild(
        st.engineActive, texts, voice, st.rate,
        function (p) {
          note(p.cached ? '命中缓存，正在加载…'
            : ('正在合成 ' + Math.min(p.i + 1, p.total) + ' / ' + p.total + ' 段…'));
        },
        function (data) {
          if (seq !== st.buildSeq) return;
          st.loading = false;
          st.ready = true;
          st.url = data.url;
          st.blocks.forEach(function (b, i) {
            if (data.blocks && data.blocks[i]) b.chars = data.blocks[i].chars || b.chars;
          });
          st.chars = st.blocks.reduce(function (acc, b) { return acc + b.chars; }, 0);
          loadFull(data.url, true);
        },
        function (err) {
          if (seq !== st.buildSeq) return;
          st.loading = false;
          if (st.engine === 'auto') {
            // 服务端不可用（断网 / 微软接口挂了 / 没装 edge-tts）→ 回落浏览器语音
            note('服务端合成失败，已切换到浏览器语音');
            st.engineActive = 'browser';
            st.browserVoice = pickBrowserVoice();
            if (!st.browserVoice) {
              note('系统里没有中文语音，请到「AI 配置 → 语音播报」改用服务端引擎', true);
              st.playing = false;
              paint();
              return;
            }
            speakBrowserBlock(st.active < 0 ? 0 : st.active);
          } else {
            st.playing = false;
            note(err && err.message || '语音合成失败', true);
          }
          paint();
        }
      );
    }

    function loadFull(url, autoplay) {
      st.url = url;
      audio.src = url;
      audio.playbackRate = speed();
      var onMeta = function () {
        if (st.url !== url) return;   // 期间切过引擎，这份元数据不作数
        st.duration = isFinite(audio.duration) ? audio.duration : 0;
        computeStarts();
        paintMarks();
        paint();
      };
      if (audio.readyState >= 1) onMeta();
      else audio.addEventListener('loadedmetadata', onMeta, { once: true });
      if (autoplay) {
        var p = audio.play();
        if (p && p.catch) {
          p.catch(function () {
            note('浏览器拦了自动播放，点一下播放键继续', true);
            st.playing = false;
            paint();
          });
        }
        startClock();
      }
      paint();
    }

    /* --- 浏览器引擎：逐段念，没有真实时长 --- */

    function speakBrowserBlock(i) {
      if (!('speechSynthesis' in window)) {
        note('当前浏览器不支持语音播报，请到「AI 配置 → 语音播报」改用服务端引擎', true);
        return;
      }
      if (i >= st.blocks.length) { finish(); return; }
      st.active = i;
      window.speechSynthesis.cancel();
      var u = new SpeechSynthesisUtterance(st.blocks[i].text);
      if (st.browserVoice) {
        u.voice = st.browserVoice;
        u.lang = st.browserVoice.lang;
      }
      u.rate = speed();
      u.onend = function () {
        if (st.playing && !st.paused) speakBrowserBlock(i + 1);
      };
      u.onerror = function (e) {
        if (e && (e.error === 'interrupted' || e.error === 'canceled')) return;
        note('浏览器语音不可用，请到「AI 配置 → 语音播报」改用服务端引擎', true);
        st.playing = false;
        paint();
      };
      st.playing = true;
      st.paused = false;
      window.speechSynthesis.speak(u);
      paint();
    }

    /* --- 播放控制 --- */

    function startClock() {
      if (st.raf) return;
      function tick() {
        st.raf = 0;
        if (!st.playing || st.paused) return;
        var t = audio.currentTime || 0;
        var idx = blockAt(t);
        if (idx !== st.active) {
          st.active = idx;
        }
        paint();
        st.raf = requestAnimationFrame(tick);
      }
      st.raf = requestAnimationFrame(tick);
    }

    // ±15 秒：按时间跳，不按段落——和播客播放器的手感一致
    function seekBy(sec) {
      if (st.engineActive === 'browser') {
        note('浏览器语音没法按时间跳，切到「服务端」引擎才支持');
        return;
      }
      if (!st.ready || !st.duration) {
        note(st.loading ? '正在合成，稍等一下…' : '还没有可播放的音频');
        return;
      }
      var t = Math.max(0, Math.min(st.duration - 0.3, (audio.currentTime || 0) + sec));
      try { audio.currentTime = t; } catch (_) {}
      st.active = blockAt(t);
      audio.playbackRate = speed();
      var p = audio.play();
      if (p && p.catch) p.catch(function () {});
      startClock();
      paint();
    }

    function finish() {
      st.playing = false;
      st.paused = false;
      if (activeSpeaker === api) activeSpeaker = null;
      paint();
      note('念完了');
    }

    // 换引擎 / 换音色后，旧音频、旧时长、就绪标记、在飞的合成请求全部作废。
    // 不作废的话点播放会接着播上一个引擎的文件——这就是「切换后没重新合成」。
    function resetAudio() {
      st.buildSeq += 1;
      st.ready = false;
      st.url = '';
      st.duration = 0;
      st.loading = false;
      st.playing = false;
      st.paused = false;
      st.active = -1;
      st.clock = 0;
      if (st.raf) { cancelAnimationFrame(st.raf); st.raf = 0; }
      if ('speechSynthesis' in window) window.speechSynthesis.cancel();
      audio.pause();
      audio.removeAttribute('src');
      audio.removeAttribute('data-url');
      try { audio.load(); } catch (_) {}
      if (activeSpeaker === api) activeSpeaker = null;
      paint();
    }

    function stopAll() {
      if ('speechSynthesis' in window) window.speechSynthesis.cancel();
      audio.pause();
      try { audio.currentTime = 0; } catch (_) {}
      st.playing = false;
      st.paused = false;
      st.active = -1;
      if (activeSpeaker === api) activeSpeaker = null;
      paint();
    }

    function pause() {
      st.paused = true;
      st.playing = false;
      if (st.engineActive === 'browser' && 'speechSynthesis' in window) {
        window.speechSynthesis.cancel();
      } else {
        audio.pause();
      }
      paint();
    }

    function resume() {
      st.paused = false;
      st.playing = true;
      if (st.engineActive === 'browser') {
        speakBrowserBlock(st.active < 0 ? 0 : st.active);
      } else {
        audio.playbackRate = speed();
        var p = audio.play();
        if (p && p.catch) p.catch(function () {});
        startClock();
      }
      paint();
    }

    function toggle() {
      if (!ensureBlocks()) return;
      if (st.paused) { claim(); resume(); return; }
      if (st.playing) { pause(); return; }

      st.engine = engineEl ? engineEl.value : st.engine;
      try { localStorage.setItem('nb:tts:engine', st.engine); } catch (_) {}
      var target = st.engine === 'browser' ? 'browser' : (st.engine === 'qwen' ? 'qwen' : 'edge');
      if (st.engineActive !== target) {
        resetAudio();
        st.engineActive = target;
      }
      claim();
      if (target === 'browser') {
        st.browserVoice = pickBrowserVoice();
        if (!st.browserVoice) {
          note('系统里没有中文语音，请到「AI 配置 → 语音播报」改用服务端引擎', true);
          return;
        }
        speakBrowserBlock(0);
        return;
      }
      if (st.ready) {
        st.playing = true;
        st.paused = false;
        audio.playbackRate = speed();
        var p = audio.play();
        if (p && p.catch) p.catch(function () {});
        startClock();
        paint();
      } else {
        build();
      }
    }

    /* --- 接线 --- */

    var openBtn = root.querySelector('[data-speak-open]');
    var fold = root.querySelector('details.reference-fold');
    if (openBtn) {
      openBtn.addEventListener('click', function (e) {
        e.preventDefault();
        e.stopPropagation();
        if (fold && !fold.open) fold.open = true;
        bar.hidden = false;
        toggle();
      });
    }

    if (toggleEl) toggleEl.addEventListener('click', toggle);

    // 只留「播放/暂停」一个键，前后是 ±15 秒：和播客播放器一致
    bar.addEventListener('click', function (e) {
      var btn = e.target.closest('button[data-speak-back], button[data-speak-fwd]');
      if (!btn) return;
      seekBy(btn.hasAttribute('data-speak-fwd') ? 15 : -15);
    });

    // 进度条：整篇一条时间轴，点哪跳哪
    if (trackEl) {
      trackEl.addEventListener('click', function (e) {
        if (st.engineActive === 'browser') return;
        if (!st.ready || !st.duration) return;
        var rect = trackEl.getBoundingClientRect();
        var ratio = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
        try { audio.currentTime = ratio * st.duration; } catch (_) {}
        st.active = blockAt(ratio * st.duration);
        st.playing = true;
        st.paused = false;
        audio.playbackRate = speed();
        var p = audio.play();
        if (p && p.catch) p.catch(function () {});
        startClock();
        paint();
      });
    }

    if (rateEl) {
      rateEl.addEventListener('change', function () {
        st.rate = rateEl.value;
        try { localStorage.setItem('nb:tts:rate', st.rate); } catch (_) {}
        if (st.engineActive === 'browser') {
          if (st.playing) speakBrowserBlock(st.active < 0 ? 0 : st.active);
        } else {
          audio.playbackRate = speed();
        }
        paint();
      });
    }

    if (engineEl) {
      engineEl.addEventListener('change', function () {
        resetAudio();
        st.engineActive = '';
        var label = engineEl.options[engineEl.selectedIndex].text;
        note('已切到 ' + label + '，点播放重新合成');
        paint();
      });
    }

    audio.addEventListener('timeupdate', function () {
      if (st.playing && !st.paused) paint();
    });
    audio.addEventListener('ended', function () {
      if (st.paused) return;
      finish();
    });
    audio.addEventListener('error', function () {
      if (!audio.getAttribute('src')) return;
      note('音频加载失败，可能是缓存被清理了；重新点播放会重新合成', true);
      st.playing = false;
      st.ready = false;
      paint();
    });

    // 换页面 / 切后台就停，别让声音跟着走
    window.addEventListener('pagehide', stopAll);

    if ('speechSynthesis' in window) {
      window.speechSynthesis.addEventListener('voiceschanged', function () {
        st.browserVoice = pickBrowserVoice();
      });
      st.browserVoice = pickBrowserVoice();
    }

    paint();
    api = { toggle: toggle, stop: stopAll };
    return api;
  }

  window.nbSpeak = function (root) { return make(root); };

  // 配置页的「试听」：合成一句就播，不经过播放条
  window.nbSpeak.preview = function (engine, text, voice, rate, onState) {
    var audio = new Audio();
    var started = false;
    streamBuild(engine === 'qwen' ? 'qwen' : 'edge', [text], voice, rate, function () {}, function (data) {
      if (started) return;
      started = true;
      audio.src = data.url;
      audio.playbackRate = RATE_SPEED[rate] || 1;
      audio.play();
      if (onState) onState('playing');
    }, function (err) {
      if (onState) onState('error', err);
    });
  };
})();
