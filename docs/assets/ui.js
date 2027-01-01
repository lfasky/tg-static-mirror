
(function () {
  // 1. Apple HIG 分段控件：自动 / 浅色 / 深色，localStorage 持久化
  var seg = document.getElementById('theme-seg');
  function current() {
    var v = null;
    try { v = localStorage.getItem('ixic-theme'); } catch (e) {}
    return (v === 'light' || v === 'dark') ? v : 'auto';
  }
  function applyTheme(mode) {
    if (mode === 'auto') document.documentElement.removeAttribute('data-theme');
    else document.documentElement.setAttribute('data-theme', mode);
    try { localStorage.setItem('ixic-theme', mode); } catch (e) {}
    if (seg) seg.querySelectorAll('button[data-mode]').forEach(function (b) {
      b.setAttribute('aria-pressed', b.getAttribute('data-mode') === mode ? 'true' : 'false');
    });
  }
  applyTheme(current());
  if (seg) seg.addEventListener('click', function (e) {
    var b = e.target.closest('button[data-mode]');
    if (b) applyTheme(b.getAttribute('data-mode'));
  });

  // 2. 返回顶部按钮
  var topBtn = document.getElementById('to-top');
  if (topBtn) {
    var onScroll = function () { topBtn.classList.toggle('show', window.scrollY > 400); };
    window.addEventListener('scroll', onScroll, { passive: true });
    onScroll();
    topBtn.addEventListener('click', function () {
      window.scrollTo({ top: 0, behavior: 'smooth' });
    });
  }

  // 3. 多图灯箱：按 post 分组，支持左右切换 / 键盘 / 点击背景关闭
  var activePopover = null, activeBtns = [], activeIdx = 0;
  function showAt(idx) {
    if (!activePopover || !activeBtns.length) return;
    activeIdx = (idx + activeBtns.length) % activeBtns.length;
    var img = activePopover.querySelector('.lb-img');
    var src = activeBtns[activeIdx].getAttribute('data-full') ||
              activeBtns[activeIdx].querySelector('img').getAttribute('src');
    var alt = activeBtns[activeIdx].querySelector('img').getAttribute('alt') || '';
    img.src = src; img.alt = alt;
    var count = activePopover.querySelector('.lb-count');
    if (count) count.textContent = activeBtns.length > 1 ? (activeIdx + 1) + ' / ' + activeBtns.length : '';
    var prev = activePopover.querySelector('.lb-prev');
    var next = activePopover.querySelector('.lb-next');
    if (prev) prev.hidden = activeBtns.length < 2;
    if (next) next.hidden = activeBtns.length < 2;
  }
  document.addEventListener('click', function (e) {
    var trigger = e.target.closest('.photo-btn[data-lb]');
    if (trigger && activePopover !== document.getElementById(trigger.getAttribute('data-lb'))) {
      var id = trigger.getAttribute('data-lb');
      activePopover = document.getElementById(id);
      activeBtns = Array.prototype.slice.call(document.querySelectorAll('.photo-btn[data-lb="' + id + '"]'));
      showAt(activeBtns.indexOf(trigger));
      return;
    }
    var nav = e.target.closest('.lb-nav');
    if (nav && activePopover) {
      e.preventDefault();
      showAt(activeIdx + (nav.classList.contains('lb-next') ? 1 : -1));
      return;
    }
    // 点击图片外的空白区域关闭灯箱
    if (e.target.classList && e.target.classList.contains('lightbox') && activePopover) {
      activePopover.hidePopover();
    }
  });
  document.addEventListener('keydown', function (e) {
    if (!activePopover || !activePopover.matches(':popover-open')) return;
    if (e.key === 'ArrowLeft') { e.preventDefault(); showAt(activeIdx - 1); }
    else if (e.key === 'ArrowRight') { e.preventDefault(); showAt(activeIdx + 1); }
  });
  // 触屏手势：左右滑动切图，双指缩放
  var touchStart = null, pinchStart = 0;
  document.addEventListener('touchstart', function (e) {
    if (!activePopover || !activePopover.matches(':popover-open')) return;
    if (e.touches.length === 2) {
      var dx = e.touches[0].clientX - e.touches[1].clientX;
      var dy = e.touches[0].clientY - e.touches[1].clientY;
      pinchStart = Math.sqrt(dx * dx + dy * dy);
      touchStart = null;
    } else if (e.touches.length === 1) {
      touchStart = { x: e.touches[0].clientX, y: e.touches[0].clientY };
      pinchStart = 0;
    }
  }, { passive: true });
  document.addEventListener('touchmove', function (e) {
    if (!activePopover || !activePopover.matches(':popover-open') || e.touches.length !== 2 || !pinchStart) return;
    var dx = e.touches[0].clientX - e.touches[1].clientX;
    var dy = e.touches[0].clientY - e.touches[1].clientY;
    var scale = Math.min(3, Math.max(1, Math.sqrt(dx * dx + dy * dy) / pinchStart));
    var img = activePopover.querySelector('.lb-img');
    if (img) img.style.transform = 'scale(' + scale.toFixed(2) + ')';
  }, { passive: true });
  document.addEventListener('touchend', function (e) {
    if (!activePopover || !activePopover.matches(':popover-open')) return;
    if (e.touches.length === 0) {
      var img = activePopover.querySelector('.lb-img');
      if (img) img.style.transform = '';
      if (touchStart && activeBtns.length > 1) {
        var t = e.changedTouches[0];
        var dx = t.clientX - touchStart.x, dy = t.clientY - touchStart.y;
        if (Math.abs(dx) > 44 && Math.abs(dx) > Math.abs(dy) * 1.4) showAt(activeIdx + (dx < 0 ? 1 : -1));
      }
      touchStart = null; pinchStart = 0;
    }
  }, { passive: true });

  // 4. 每页条数切换：按当前页首条文章的位置定位目标页，避免切档后跳回第一页
  var sizeSel = document.getElementById('pg-size-select');
  if (sizeSel) sizeSel.addEventListener('change', function () {
    var next = parseInt(sizeSel.value, 10);
    var base = document.body.getAttribute('data-site-url') || '';
    var start = parseInt(document.body.getAttribute('data-start') || '0', 10);
    var page = next === 0 ? 1 : Math.floor(start / next) + 1;
    var href;
    if (next === 0) href = base + '/all/';
    else if (next === 20) href = page === 1 ? base + '/' : base + '/page/' + page + '/';
    else href = page === 1 ? base + '/per/' + next + '/' : base + '/per/' + next + '/' + page + '/';
    window.location.href = href;
  });

  // 5. 分享本文：优先 Web Share API，降级复制链接
  var shareBtn = document.getElementById('share-btn');
  if (shareBtn) shareBtn.addEventListener('click', function () {
    var url = location.href;
    if (navigator.share) {
      navigator.share({ title: document.title, url: url }).catch(function () {});
    } else if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(url).then(function () {
        shareBtn.textContent = '已复制链接';
        setTimeout(function () { shareBtn.textContent = '分享本文'; }, 1800);
      }).catch(function () {});
    }
  });

  // 6. 键盘导航：J/K 上下条，G 首页，H 归档
  var kbdIdx = -1;
  document.addEventListener('keydown', function (e) {
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    var tag = (document.activeElement && document.activeElement.tagName) || '';
    if (tag === 'INPUT' || tag === 'TEXTAREA' || document.querySelector('[popover]:popover-open')) return;
    var key = e.key.toLowerCase();
    var base = document.body.getAttribute('data-site-url') || '';
    if (key === 'g') { window.location.href = base + '/'; return; }
    if (key === 'h') { window.location.href = base + '/archive/'; return; }
    if (key !== 'j' && key !== 'k') return;
    var rows = Array.prototype.slice.call(document.querySelectorAll('.item, .archive-row'));
    if (!rows.length) return;
    e.preventDefault();
    kbdIdx = Math.min(rows.length - 1, Math.max(0, kbdIdx + (key === 'j' ? 1 : -1)));
    rows.forEach(function (r, i) { r.classList.toggle('kbd-active', i === kbdIdx); });
    rows[kbdIdx].scrollIntoView({ behavior: 'smooth', block: 'center' });
  });

  // 7. PWA：注册 Service Worker，缓存已访问页与本地图片
  if ('serviceWorker' in navigator && location.protocol.indexOf('http') === 0) {
    navigator.serviceWorker.register('/sw.js').catch(function () {});
  }

  // 8. 返回来源列表位置：读取 ?from= 并同步返回链接与上下篇导航
  var from = new URLSearchParams(location.search).get('from') || '/';
    if (!/^\/(page\/\d+|per\/\d+(\/\d+)?|all|archive|topics|links)?\/?$/.test(from)) from = '/';
  var back = document.querySelector('.back-link');
  if (back) {
    back.setAttribute('href', (document.body.getAttribute('data-site-url') || '') + from);
    back.textContent = from === '/archive/' ? '← 返回归档'
      : (from === '/topics/' ? '← 返回话题'
      : (from === '/links/' ? '← 返回链接'
      : (from === '/' ? '← 返回首页' : '← 返回列表')));
  }
  document.querySelectorAll('.pager a').forEach(function (a) {
    a.setAttribute('href', a.getAttribute('href') + '?from=' + from);
  });

  // 9. 链接导航页：纯前端过滤域名 / URL / 来源标题
  var linkFilter = document.getElementById('link-filter');
  if (linkFilter) {
    var linkRows = Array.prototype.slice.call(document.querySelectorAll('.link-row'));
    var linkGroups = Array.prototype.slice.call(document.querySelectorAll('.link-group'));
    var linkMeta = document.getElementById('link-filter-meta');
    linkFilter.addEventListener('input', function () {
      var terms = linkFilter.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
      var shown = 0;
      linkRows.forEach(function (row) {
        var key = row.getAttribute('data-key') || '';
        var ok = terms.every(function (t) { return key.indexOf(t) !== -1; });
        row.hidden = !ok;
        if (ok) shown++;
      });
      linkGroups.forEach(function (g) {
        g.hidden = !g.querySelector('.link-row:not([hidden])');
      });
      if (linkMeta) linkMeta.textContent = terms.length ? '匹配 ' + shown + ' 条链接' : '';
    });
  }

  // 10. 离线全量保存：独立 Cache Storage，分批写入并显示进度，可取消 / 清除
  var offlineBox = document.getElementById('offline-box');
  if (offlineBox) {
    var OFFLINE_CACHE = 'ixic-offline-full';
    var saveBtn = document.getElementById('offline-btn');
    var clearBtn = document.getElementById('offline-clear');
    var statusEl = document.getElementById('offline-status');
    var running = false, cancelFlag = false;
    function refreshState() {
      if (!('caches' in window)) return;
      caches.has(OFFLINE_CACHE).then(function (ok) {
        if (clearBtn) clearBtn.hidden = !ok;
        if (saveBtn && !running) saveBtn.textContent = ok ? '更新离线包' : '离线保存';
        if (statusEl && ok && !running) statusEl.textContent = '已保存全站，可离线浏览';
      }).catch(function () {});
    }
    refreshState();
    if (saveBtn) saveBtn.addEventListener('click', function () {
      if (running) { cancelFlag = true; saveBtn.textContent = '正在取消…'; return; }
      if (!('caches' in window) || !('serviceWorker' in navigator)) {
        if (statusEl) statusEl.textContent = '当前浏览器不支持离线保存';
        return;
      }
      running = true; cancelFlag = false;
      saveBtn.textContent = '取消保存';
      if (statusEl) statusEl.textContent = '准备离线清单…';
      fetch('/offline-manifest.json', { cache: 'no-store' }).then(function (r) {
        if (!r.ok) throw new Error('清单读取失败');
        return r.json();
      }).then(function (m) {
        var urls = m.urls || [];
        return caches.open(OFFLINE_CACHE).then(function (c) {
          return c.keys().then(function (keys) {
            return Promise.all(keys.map(function (k) { return c.delete(k); }));
          }).then(function () {
            var i = 0, ok = 0, fail = 0, CONC = 6;
            function worker() {
              if (cancelFlag || i >= urls.length) return Promise.resolve();
              var u = urls[i++];
              return c.add(new Request(u, { cache: 'reload' })).then(function () { ok++; })
                .catch(function () { fail++; })
                .then(function () {
                  if (statusEl) statusEl.textContent = '已保存 ' + (ok + fail) + ' / ' + urls.length
                    + (fail ? '（失败 ' + fail + '）' : '');
                  return worker();
                });
            }
            var pool = [];
            for (var n = 0; n < Math.min(CONC, urls.length); n++) pool.push(worker());
            return Promise.all(pool).then(function () {
              if (cancelFlag) {
                return caches.delete(OFFLINE_CACHE).then(function () {
                  if (statusEl) statusEl.textContent = '已取消，未保留离线包';
                });
              }
              if (statusEl) statusEl.textContent = '已保存 ' + ok + ' 项，可离线浏览'
                + (fail ? '（' + fail + ' 项失败）' : '');
            });
          });
        });
      }).catch(function (err) {
        if (statusEl) statusEl.textContent = '保存失败：' + (err && err.message ? err.message : '网络异常');
      }).finally(function () {
        running = false;
        refreshState();
      });
    });
    if (clearBtn) clearBtn.addEventListener('click', function () {
      caches.delete(OFFLINE_CACHE).then(function () {
        if (statusEl) statusEl.textContent = '已清除离线包';
        refreshState();
      });
    });
  }
})();
