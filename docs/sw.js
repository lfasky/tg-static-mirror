const CACHE = 'ixic-static-v3';
const OFFLINE_CACHE = 'ixic-offline-full';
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
  // 保留用户主动保存的全量离线包，仅清理常规缓存
  e.waitUntil(caches.keys().then(function (keys) {
    return Promise.all(keys.filter(function (k) { return k !== CACHE && k !== OFFLINE_CACHE; })
      .map(function (k) { return caches.delete(k); }));
  }).then(function () { return self.clients.claim(); }));
});
self.addEventListener('fetch', function (e) {
  if (e.request.method !== 'GET') return;
  var url = new URL(e.request.url);
  if (url.origin !== self.location.origin) return;
  var isMedia = url.pathname.indexOf('/media/') === 0 || /\.(webp|png|jpe?g|gif)$/.test(url.pathname);
  var put = function (res) {
    if (res.ok) {
      var copy = res.clone();
      caches.open(CACHE).then(function (c) {
        return c.put(e.request, copy).then(function () { return trimCache(c); });
      }).catch(function () {});
    }
    return res;
  };
  if (isMedia) {
    // 图片：缓存优先，本地化资源不变且省流量
    e.respondWith(caches.match(e.request).then(function (hit) {
      return hit || fetch(e.request).then(put);
    }));
  } else {
    // HTML/JSON：网络优先保证 15 分钟更新生效，离线回退常规缓存与全量离线包
    e.respondWith(fetch(e.request).then(put).catch(function () {
      var ignore = e.request.mode === 'navigate' ? { ignoreSearch: true } : {};
      return caches.match(e.request, ignore).then(function (hit) {
        if (hit) return hit;
        return caches.open(OFFLINE_CACHE).then(function (c) { return c.match(e.request, ignore); })
          .then(function (h) { return h || caches.match('/index.html'); });
      });
    }));
  }
});
