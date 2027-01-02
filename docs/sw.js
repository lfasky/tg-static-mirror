const CACHE = 'ixic-static-v5';
const PRECACHE = ['/', '/manifest.webmanifest', '/archive/', '/topics/', '/links/'];
const MAX_ENTRIES = 200;
// 限制缓存条目数，避免长期浏览撑爆浏览器 Storage
function trimCache(cache) {
  return cache.keys().then(function (keys) {
    if (keys.length <= MAX_ENTRIES) return;
    return Promise.all(keys.slice(0, keys.length - MAX_ENTRIES).map(function (k) {
      return cache.delete(k);
    }));
  });
}
self.addEventListener('install', function (e) {
  // 搜索索引按需加载，不进预缓存，首屏省约 300KB
  e.waitUntil(caches.open(CACHE).then(function (c) { return c.addAll(PRECACHE); })
    .then(function () { return self.skipWaiting(); }).catch(function () {}));
});
self.addEventListener('activate', function (e) {
  // 清理旧版本常规缓存与历史全量离线包（已移除离线保存功能）
  e.waitUntil(caches.keys().then(function (keys) {
    return Promise.all(keys.filter(function (k) { return k !== CACHE; })
      .map(function (k) { return caches.delete(k); }));
  }).then(function () { return self.clients.claim(); }));
});
self.addEventListener('fetch', function (e) {
  if (e.request.method !== 'GET') return;
  var url = new URL(e.request.url);
  if (url.origin !== self.location.origin) return;
  var isMedia = url.pathname.indexOf('/media/') === 0 || /\.(webp|png|jpe?g|gif)$/.test(url.pathname);
  // 带 ?v=内容哈希 的静态资源内容不可变，缓存优先，重复访问零网络等待
  var isAsset = url.pathname.indexOf('/assets/') === 0;
  var put = function (res) {
    if (res.ok) {
      var copy = res.clone();
      caches.open(CACHE).then(function (c) {
        return c.put(e.request, copy).then(function () { return trimCache(c); });
      }).catch(function () {});
    }
    return res;
  };
  if (isMedia || isAsset) {
    // 图片与版本化资源：缓存优先，本地化资源不变且省流量
    e.respondWith(caches.match(e.request).then(function (hit) {
      return hit || fetch(e.request).then(put);
    }));
  } else {
    // HTML/JSON：网络优先保证 15 分钟更新生效，离线回退常规缓存
    e.respondWith(fetch(e.request).then(put).catch(function () {
      var ignore = e.request.mode === 'navigate' ? { ignoreSearch: true } : {};
      return caches.match(e.request, ignore).then(function (hit) { return hit || caches.match('/index.html'); });
    }));
  }
});
