const CACHE = 'ixic-static-v1';
const PRECACHE = ['/', '/index.html', '/manifest.webmanifest', '/search-index.json', '/archive/'];
self.addEventListener('install', function (e) {
  e.waitUntil(caches.open(CACHE).then(function (c) { return c.addAll(PRECACHE); })
    .then(function () { return self.skipWaiting(); }).catch(function () {}));
});
self.addEventListener('activate', function (e) {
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
  var put = function (res) {
    if (res.ok) { var copy = res.clone(); caches.open(CACHE).then(function (c) { c.put(e.request, copy); }); }
    return res;
  };
  if (isMedia) {
    // 图片：缓存优先，本地化资源不变且省流量
    e.respondWith(caches.match(e.request).then(function (hit) {
      return hit || fetch(e.request).then(put);
    }));
  } else {
    // HTML/JSON：网络优先保证 15 分钟更新生效，离线回退缓存
    e.respondWith(fetch(e.request).then(put).catch(function () {
      return caches.match(e.request).then(function (hit) { return hit || caches.match('/index.html'); });
    }));
  }
});
