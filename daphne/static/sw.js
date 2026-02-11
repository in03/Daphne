// Minimal service worker for PWA installability (Add to Home Screen)
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', () => self.clients.claim());
