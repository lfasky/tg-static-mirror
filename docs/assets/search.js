
(function () {
  var input = document.getElementById('q');
  var box = document.getElementById('search-hits');
  var meta = document.getElementById('search-meta');
  var clearBtn = document.getElementById('search-clear');
  var hideIds = (document.body.getAttribute('data-hide-on-search') || '').split(',').filter(Boolean);
  var indexUrl = document.body.getAttribute('data-index') || 'search-index.json';
  var fromPath = location.pathname;
  if (!/^\/(page\/\d+|per\/\d+(\/\d+)?|all|archive|topics|links)?\/?$/.test(fromPath)) fromPath = '';
  var data = null, timer = null, loading = false;
  // 安全高亮：用 DOM 文本节点 + <mark> 构造，避免 innerHTML 注入；支持多关键词
  function escapeRe(s) { return s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'); }
  function appendHighlight(parent, text, terms) {
    // 长词优先，避免「中 中国」时把「中国」拆成「中」+「国」
    var ordered = terms.slice().sort(function (a, b) { return b.length - a.length; });
    var re = new RegExp('(' + ordered.map(escapeRe).join('|') + ')', 'gi');
    text.split(re).forEach(function (part) {
      if (!part) return;
      if (terms.some(function (t) { return part.toLocaleLowerCase() === t; })) {
        var mark = document.createElement('mark');
        mark.textContent = part;
        parent.appendChild(mark);
      } else {
        parent.appendChild(document.createTextNode(part));
      }
    });
  }
  function snippet(text, terms) {
    var lower = text.toLocaleLowerCase();
    var idx = -1, len = 0;
    terms.forEach(function (t) {
      var p = lower.indexOf(t);
      if (p !== -1 && (idx === -1 || p < idx)) { idx = p; len = t.length; }
    });
    if (idx < 0) return text.slice(0, 120);
    var start = Math.max(0, idx - 40);
    var end = Math.min(text.length, idx + len + 80);
    return (start ? '…' : '') + text.slice(start, end) + (end < text.length ? '…' : '');
  }
  function clearView() {
    box.hidden = true; box.textContent = '';
    hideIds.forEach(function (id) { var el = document.getElementById(id); if (el) el.hidden = false; });
    if (meta) meta.textContent = '';
    if (clearBtn) clearBtn.hidden = true;
  }
  function run(q) {
    q = q.trim().toLocaleLowerCase();
    if (!q) { clearView(); return; }
    if (clearBtn) clearBtn.hidden = false;
    if (data) { render(q); return; }
    if (loading) return; // 加载完成后统一以输入框当前值为准渲染，避免过期结果
    loading = true;
    if (meta) meta.textContent = '正在加载搜索索引…';
    fetch(indexUrl).then(function (r) {
      if (!r.ok) throw new Error('bad status');
      return r.json();
    }).then(function (j) {
      data = j.items || []; loading = false;
      // 以输入框当前值为准：加载期间清空输入时不再渲染过期结果
      var cur = input.value.trim().toLocaleLowerCase();
      if (!cur) { clearView(); return; }
      render(cur);
    }).catch(function () {
      loading = false;
      if (meta) meta.textContent = '搜索索引加载失败，请刷新重试';
    });
  }
  function render(q) {
    var terms = q.trim().split(/\s+/).filter(Boolean);
    var hits = data.filter(function (p) {
      var hay = (p.id + ' ' + p.title + ' ' + p.text + ' ' + (p.pinyin || '')).toLocaleLowerCase();
      return terms.every(function (t) { return hay.indexOf(t) !== -1; });
    });
    hideIds.forEach(function (id) { var el = document.getElementById(id); if (el) el.hidden = true; });
    box.textContent = '';
    if (meta) meta.textContent = '找到 ' + hits.length + ' 条结果' + (hits.length > 100 ? '（显示前 100 条）' : '');
    if (!hits.length) {
      var empty = document.createElement('p');
      empty.className = 'search-meta'; empty.textContent = '没有匹配的文章';
      box.appendChild(empty); box.hidden = false; return;
    }
    hits.slice(0, 100).forEach(function (p) {
      var a = document.createElement('a');
      a.className = 'hit';
      a.href = p.href + (fromPath ? '?from=' + encodeURIComponent(fromPath) : '');
      var t = document.createElement('span'); t.className = 'hit-title';
      appendHighlight(t, p.title || ('#' + p.id), terms);
      var m = document.createElement('span'); m.className = 'hit-meta';
      m.textContent = (p.date || '') + ' · #' + p.id;
      var s = document.createElement('span'); s.className = 'hit-snippet';
      appendHighlight(s, snippet(p.text || '', terms), terms);
      a.appendChild(t); a.appendChild(m); a.appendChild(s);
      box.appendChild(a);
    });
    box.hidden = false;
  }
  input.addEventListener('input', function () {
    clearTimeout(timer); timer = setTimeout(function () { run(input.value); }, 120);
  });
  if (clearBtn) clearBtn.addEventListener('click', function () {
    input.value = ''; clearView(); input.focus();
  });
  document.addEventListener('keydown', function (e) {
    if (e.key === '/' && !e.ctrlKey && !e.metaKey && !e.altKey) {
      var tag = (document.activeElement && document.activeElement.tagName) || '';
      if (tag !== 'INPUT' && tag !== 'TEXTAREA') { e.preventDefault(); input.focus(); }
    } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
      e.preventDefault(); input.focus(); input.select();
    } else if (e.key === 'Escape' && document.activeElement === input) {
      input.value = ''; clearView(); input.blur();
    }
  });
})();
