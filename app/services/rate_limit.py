"""Einfache Ratenbegrenzung fuer oeffentliche Formulare (feste Zeitfenster).

Zaehler liegen in Redis (gemeinsam fuer alle Gunicorn-Worker). Ist Redis nicht erreichbar, zaehlt
jeder Prozess fuer sich (schwaecher, aber nie ganz ohne Schutz) - eine Stoerung von Redis darf die
oeffentliche Terminbuchung nicht lahmlegen. Schluessel enthalten nur einen Hash des Merkmals (z. B.
der IP-Adresse), nie den Klartext.

RATE_LIMIT_BACKEND = "memory" (Tests) zaehlt ausschliesslich im Prozess."""

from __future__ import annotations

import hashlib
import threading
import time

from flask import current_app

_lock = threading.Lock()


def _digest(value: str) -> str:
    secret = current_app.config.get("SECRET_KEY") or ""
    return hashlib.sha256(f"{secret}|{value}".encode("utf-8")).hexdigest()[:32]


def _memory_store() -> dict:
    return current_app.extensions.setdefault("zentriq_rate_limit", {})


def _memory_hit(key: str, window: int, amount: int) -> int:
    now = time.time()
    with _lock:
        store = _memory_store()
        count, expires = store.get(key, (0, now + window))
        if expires <= now:
            count, expires = 0, now + window
        count += amount
        store[key] = (count, expires)
        if len(store) > 50_000:  # nie unbegrenzt wachsen
            for k in [k for k, (_, exp) in store.items() if exp <= now]:
                store.pop(k, None)
        return count


def _redis_client():
    client = current_app.extensions.get("zentriq_rate_limit_redis")
    if client is None:
        import redis

        url = current_app.config.get("RATE_LIMIT_REDIS_URL") or current_app.config.get("CELERY_BROKER_URL")
        client = redis.Redis.from_url(url, socket_timeout=0.3, socket_connect_timeout=0.3)
        current_app.extensions["zentriq_rate_limit_redis"] = client
    return client


def _count(bucket: str, subject: str, window: int, amount: int) -> int:
    key = f"zq:rl:{bucket}:{window}:{_digest(subject)}"
    if current_app.config.get("RATE_LIMIT_BACKEND", "redis") == "redis":
        try:
            client = _redis_client()
            pipe = client.pipeline()
            pipe.incrby(key, amount)
            pipe.expire(key, window, nx=True)
            return int(pipe.execute()[0])
        except Exception:  # noqa: BLE001 - Redis-Stoerung: im Prozess weiterzaehlen
            current_app.logger.warning("rate_limit.redis_unavailable bucket=%s", bucket)
    return _memory_hit(key, window, amount)


def hit(bucket: str, subject: str, limit: int, window_seconds: int) -> bool:
    """Zaehlt einen Versuch und gibt True zurueck, solange das Limit nicht ueberschritten ist."""
    if limit <= 0:
        return True
    return _count(bucket, subject, window_seconds, 1) <= limit


def peek(bucket: str, subject: str, limit: int, window_seconds: int) -> bool:
    """Prueft, ob noch ein Versuch frei ist, ohne zu zaehlen."""
    if limit <= 0:
        return True
    return _count(bucket, subject, window_seconds, 0) < limit
