import json
import logging
import time
import uuid

from fastapi.responses import Response
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Gauge
from prometheus_client import Histogram, generate_latest


def instrument(app):
    registry = CollectorRegistry()
    count = Counter(
        "scoring_http_requests", "HTTP requests", ["route", "status"], registry=registry
    )
    latency = Histogram(
        "scoring_http_duration_seconds",
        "Request duration",
        ["route"],
        registry=registry,
        buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.15, 0.25, 0.5, 1, 2.5, 5, 10),
    )
    models = Gauge(
        "scoring_model_info", "Loaded model", ["variant", "version"], registry=registry
    )
    logger = logging.getLogger("pd_model.http")
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False

    @app.middleware("http")
    async def measure(request, call_next):
        start = time.perf_counter()
        request.state.prediction_id = str(uuid.uuid4())
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            response.headers["X-Request-ID"] = request.state.prediction_id
            if route_release := getattr(request.state, "release", None):
                response.headers["X-Model-Release"] = route_release
            return response
        finally:
            route = getattr(request.scope.get("route"), "path", "unmatched")
            delta = time.perf_counter() - start
            count.labels(route, str(status)).inc()
            latency.labels(route).observe(delta)
            if route == "/predict" or status >= 500:
                logger.info(
                    json.dumps(
                        {
                            "event": "http",
                            "route": route,
                            "status": status,
                            "request_id": request.state.prediction_id,
                            "duration_ms": round(delta * 1000, 2),
                            "version": getattr(request.state, "version", None),
                        }
                    )
                )

    @app.get("/metrics", include_in_schema=False)
    def metrics():
        return Response(
            generate_latest(registry), headers={"Content-Type": CONTENT_TYPE_LATEST}
        )

    return models
