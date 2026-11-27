const CACHE = 'ledgrflow-v14'; // v14: home-screen app fills the screen; app lock
const STATIC = [
  '/',
  '/dashboard',
  '/record',
  '/obligations',
  '/history',
  '/budgets',
  '/analytics',
  '/settings',
  '/static/css/bootstrap.min.css',
  '/static/css/custom.css',
  '/static/js/chart.umd.min.js',
  '/static/js/Sortable.min.js',
  '/static/manifest.json'
];

// ── INDEXEDDB SETUP PARA SA OFFLINE TRANSACTIONS ──
const DB_NAME = 'LedgrFlowSyncDB';
function openDB() {
  return new Promise((resolve, reject) => {
    const req = indexedDB.open(DB_NAME, 1);
    req.onupgradeneeded = e => e.target.result.createObjectStore('outbox', { autoIncrement: true });
    req.onsuccess = e => resolve(e.target.result);
    req.onerror = e => reject(e.target.error);
  });
}

async function saveToOutbox(request) {
  try {
    const db = await openDB();
    const tx = db.transaction('outbox', 'readwrite');
    const store = tx.objectStore('outbox');
    const url = request.url;
    const headers = [...request.headers.entries()];
    const body = await request.clone().text();
    // queuedAt: when the user actually made the entry. The server stamps a
    // record with the time it arrives, which for a replay is hours later.
    store.add({ url, headers, body, queuedAt: Date.now() });
  } catch (e) { console.error('Failed to save to outbox', e); }
}

async function replayOutbox() {
  const db = await openDB();
  const tx = db.transaction('outbox', 'readwrite');
  const store = tx.objectStore('outbox');
  const req = store.getAll();

  req.onsuccess = async () => {
    const items = req.result;
    const keys = await new Promise((resolve) => {
      const kr = db.transaction('outbox', 'readonly').objectStore('outbox').getAllKeys();
      kr.onsuccess = () => resolve(kr.result);
      kr.onerror = () => resolve([]);
    });

    const done = [];
    for (let i = 0; i < items.length; i++) {
      try {
        const res = await fetch(items[i].url, {
          method: 'POST',
          headers: items[i].queuedAt
            ? [...items[i].headers, ['X-Queued-At', String(items[i].queuedAt)]]
            : items[i].headers,
          body: items[i].body
        });
        // 2xx succeeded. 4xx is terminal -- an expired CSRF token, or an
        // idempotency key the server already applied. Retrying either forever
        // is worse than dropping it. Only 5xx and network errors are retried.
        if (res.ok || (res.status >= 400 && res.status < 500)) done.push(keys[i]);
      } catch (e) { /* offline again -- keep for the next sync */ }
    }

    // Delete only what actually resolved. The old code cleared the whole
    // store regardless, silently discarding anything that had failed.
    const del = db.transaction('outbox', 'readwrite').objectStore('outbox');
    done.forEach((k) => del.delete(k));
  };
}

// ── APP UPDATES AT INSTALLATION ──
self.addEventListener('install', (e) => {
  self.skipWaiting();
  e.waitUntil(
    // cache: 'reload' -- PythonAnywhere sends no Cache-Control on static
    // files, so a plain fetch may be answered from a stale HTTP cache.
    caches.open(CACHE).then((c) => c.addAll(STATIC.map((u) => new Request(u, { cache: 'reload' }))))
  );
});

self.addEventListener('activate', (e) => {
  e.waitUntil(
    caches.keys().then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
  );
  self.clients.claim();
});

// ── SMART FETCH INTERCEPTOR (BULLETPROOF OFFLINE) ──
self.addEventListener('fetch', (e) => {
  if (e.request.method === 'POST') {
    e.respondWith(
      fetch(e.request.clone()).catch(async () => {
        await saveToOutbox(e.request);
        if ('sync' in self.registration) {
          self.registration.sync.register('sync-transactions');
        }
        return Response.redirect('/dashboard?offline_saved=1', 303);
      })
    );
    return;
  }

  if (e.request.method !== 'GET' || e.request.url.includes('/api/')) return;

  // Never keep these in the cache. The page branch below stores every
  // successful same-origin response, which would leave the owner-only admin
  // page readable offline by the next person on the device, and would hand
  // back an old calendar file after a bill's date had changed.
  const path = new URL(e.request.url).pathname;
  if (path === '/admin' || path.startsWith('/admin/') || path.endsWith('/calendar.ics')) return;

  if (e.request.url.includes('/static/')) {
    // Stale-while-revalidate. Answer from the cache when we can -- it is fast
    // and works offline -- but ALWAYS fetch the current file in the background
    // and store it, so the next load gets whatever was deployed.
    //
    // This used to be cache-first, fetching only on a miss. The cache name
    // never changed, so a deployed manifest, stylesheet or image never reached
    // anyone who already had the app installed.
    e.respondWith(
      caches.open(CACHE).then((cache) =>
        cache.match(e.request).then((cached) => {
          // cache: 'no-cache' forces a conditional request to the server
          // (a cheap 304 when nothing changed). PythonAnywhere serves static
          // files without Cache-Control, so the browser otherwise applies
          // heuristic freshness and can skip the server for days.
          const network = fetch(e.request.url, { cache: 'no-cache', credentials: 'same-origin' }).then((res) => {
            if (res.ok) cache.put(e.request, res.clone());
            return res;
          }).catch(() => cached);
          if (cached) {
            e.waitUntil(network);
            return cached;
          }
          return network;
        })
      )
    );
  } else {
    // Para sa App Pages: Subukan muna sa Network para fresh, tapos Local Cache, tapos Offline HTML kung wala pa rin.
    e.respondWith(
      fetch(e.request).then((res) => {
        if (res.ok && e.request.url.startsWith(self.location.origin)) {
          const clone = res.clone();
          caches.open(CACHE).then((c) => c.put(e.request, clone));
        }
        return res;
      }).catch(async () => {
        const cachedRes = await caches.match(e.request);
        if (cachedRes) {
          return cachedRes;
        }
        if (e.request.mode === 'navigate' || (e.request.headers.get('accept') && e.request.headers.get('accept').includes('text/html'))) {
          return new Response(OFFLINE_HTML, { status: 200, headers: { 'Content-Type': 'text/html' } });
        }
      })
    );
  }
});

// ── BACKGROUND SYNC ──
self.addEventListener('sync', (event) => {
  if (event.tag === 'sync-transactions') {
    event.waitUntil(replayOutbox());
  }
});

self.addEventListener('periodicsync', (event) => {
  if (event.tag === 'get-dashboard-updates') {
    event.waitUntil(fetch('/').then((res) => {
      if (res.ok) return caches.open(CACHE).then((cache) => cache.put('/', res));
    }).catch(() => {}));
  }
});

self.addEventListener('push', (event) => {
  const options = {
    body: event.data ? event.data.text() : 'You have a new alert in LedgrFlow.',
    icon: '/static/icon/logo.png',
    badge: '/static/icon/logo.png',
    vibrate: [100, 50, 100],
    data: { dateOfArrival: Date.now(), primaryKey: '2' }
  };
  event.waitUntil(self.registration.showNotification('LedgrFlow', options));
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  event.waitUntil(self.clients.openWindow('/'));
});