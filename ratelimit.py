"""
Small in-process guards for expensive endpoints.

Gunicorn runs one worker (gunicorn.conf.py), so process memory is the whole
picture and no shared store is needed. If that changes to several workers or
instances, each keeps its own counts and the effective limit multiplies.
"""
import threading
import time
from collections import deque


class SlidingWindowLimiter:
    """At most `limit` hits per `window` seconds for each key."""

    def __init__(self, limit, window):
        self.limit = limit
        self.window = window
        self._hits = {}
        self._lock = threading.Lock()

    def hit(self, key, now=None):
        """
        Record a hit. Returns 0 if allowed, otherwise the seconds until the
        key may try again.
        """
        now = time.monotonic() if now is None else now
        cutoff = now - self.window
        with self._lock:
            hits = self._hits.setdefault(key, deque())
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if len(hits) >= self.limit:
                return max(1, int(hits[0] - cutoff) + 1)
            hits.append(now)
            # Drop idle keys now and then so the dict cannot grow without bound
            if len(self._hits) > 10000:
                for k in [k for k, v in self._hits.items() if not v or v[-1] <= cutoff]:
                    del self._hits[k]
            return 0

    def reset(self):
        with self._lock:
            self._hits.clear()


def client_ip(request, proxy_hops=1):
    """
    The caller's address as seen by our nearest trusted proxy.

    Render puts the app behind its proxy, so remote_addr is the proxy. The
    left of X-Forwarded-For is whatever the client sent and can be forged;
    the entry `proxy_hops` from the right was added by infrastructure we trust.
    """
    forwarded = request.headers.get('X-Forwarded-For', '')
    parts = [p.strip() for p in forwarded.split(',') if p.strip()]
    if proxy_hops > 0 and len(parts) >= proxy_hops:
        return parts[-proxy_hops]
    return request.remote_addr or 'unknown'
