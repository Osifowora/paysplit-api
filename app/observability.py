"""Structured JSON logs with request ids, personal-data redaction, and optional Sentry error tracking."""
import contextvars
import json
import logging
import re
import time
import uuid

from fastapi import FastAPI, Request

from app.config import get_settings

request_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("request_id", default=None)

# Emails, and 10-11 digit numbers (account numbers, BVN, NIN), never reach the logs.
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_LONG_DIGITS = re.compile(r"(?<!\d)\d{10,11}(?!\d)")


def redact(text: str) -> str:
    text = _EMAIL.sub(lambda m: m.group(0)[0] + "***@" + m.group(0).split("@", 1)[1], text)
    return _LONG_DIGITS.sub(lambda m: "*" * (len(m.group(0)) - 4) + m.group(0)[-4:], text)


class JsonFormatter(logging.Formatter):
    _SKIP = set(vars(logging.makeLogRecord({}))) | {"message", "asctime"}

    def format(self, record: logging.LogRecord) -> str:
        out = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)) + f".{int(record.msecs):03d}Z",
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": redact(record.getMessage()),
        }
        if rid := request_id.get():
            out["request_id"] = rid
        for key, value in vars(record).items():
            if key not in self._SKIP and not key.startswith("_"):
                out[key] = value
        if record.exc_info:
            out["exc"] = redact(self.formatException(record.exc_info))
        return json.dumps(out, default=str)


def setup_logging() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.INFO)
    logging.getLogger("uvicorn.access").disabled = True  # replaced by the request log below
    logging.getLogger("httpx").setLevel(logging.WARNING)  # its lines carry provider URLs and references


def _scrub(event, _hint):
    """Sentry: drop request bodies, cookies and headers (they carry tokens, IDs and selfies)."""
    req = event.get("request") or {}
    for key in ("data", "cookies", "headers", "query_string"):
        req.pop(key, None)
    event.pop("user", None)
    return event


def setup_sentry() -> bool:
    s = get_settings()
    if not s.sentry_dsn or s.app_env == "development":  # local runs never report
        return False
    try:
        import sentry_sdk

        # No request bodies, and _scrub strips headers, cookies and user data from every event.
        sentry_sdk.init(dsn=s.sentry_dsn, environment=s.app_env, traces_sample_rate=0.0,
                        max_request_body_size="never", before_send=_scrub)
    except Exception:  # error tracking must never stop the API from starting
        logging.getLogger("paysplit.observability").exception("Sentry could not start")
        return False
    return True


def install_request_logging(app: FastAPI) -> None:
    log = logging.getLogger("paysplit.http")

    @app.middleware("http")
    async def _log_requests(request: Request, call_next):
        given = request.headers.get("x-request-id", "")
        rid = given if re.fullmatch(r"[A-Za-z0-9-]{8,64}", given) else uuid.uuid4().hex
        token = request_id.set(rid)
        start = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            response.headers["X-Request-ID"] = rid
            return response
        finally:
            log.info("request", extra={"method": request.method, "path": request.url.path, "status": status,
                                       "duration_ms": round((time.perf_counter() - start) * 1000, 1)})
            request_id.reset(token)
