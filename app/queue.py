from functools import lru_cache
from urllib.parse import parse_qs, urlsplit

from redis import Redis
from rq import Queue

from app.core.config import get_settings


def _redis_url() -> str:
    url = get_settings().redis_url
    if not url:
        raise RuntimeError("REDIS_URL is required")
    return url


def _redis_connection_options(url: str) -> dict[str, int | str | bool]:
    options: dict[str, int | str | bool] = {
        "socket_connect_timeout": 5,
        "socket_timeout": 5,
        "health_check_interval": 30,
    }
    if url.startswith("rediss://"):
        query = parse_qs(urlsplit(url).query)
        if any(value.lower() != "required" for value in query.get("ssl_cert_reqs", [])):
            raise RuntimeError("REDIS_URL must not disable TLS certificate verification")
        if any(
            value.lower() not in ("true", "yes", "1")
            for value in query.get("ssl_check_hostname", [])
        ):
            raise RuntimeError("REDIS_URL must not disable TLS hostname verification")
        options.update(ssl_cert_reqs="required", ssl_check_hostname=True)
    elif not url.startswith("redis://"):
        raise RuntimeError("REDIS_URL must use redis:// or rediss://")
    return options


@lru_cache
def get_redis_connection() -> Redis:
    url = _redis_url()
    return Redis.from_url(url, **_redis_connection_options(url))


@lru_cache
def get_queue() -> Queue:
    return Queue("rnr", connection=get_redis_connection())
