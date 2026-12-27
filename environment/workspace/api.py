from fastapi import FastAPI, HTTPException

from .engine import Engine


def make_app(path):
    service = Engine(path)
    app = FastAPI()

    @app.post("/v1/orders/{oid}/{op}")
    def submit(oid: str, op: str, body: dict):
        try:
            return service.execute(op=op, oid=oid, **body)
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=409, detail="conflict") from exc

    @app.get("/v1/orders/{oid}")
    def get_order(oid: str):
        result = service.order(oid)
        if result is None:
            raise HTTPException(status_code=404, detail="missing")
        return result

    @app.get("/v1/inventory/{sku}")
    def get_stock(sku: str):
        result = service.stock(sku)
        if result is None:
            raise HTTPException(status_code=404, detail="missing")
        return result

    return app
