import logging
import time
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from app.config import settings
from app.routers import convert, health, jobs, proxy, send_to_orthanc
from app.services.orthanc_client import orthanc_client
from app.services.worker_dispatcher import worker_dispatcher

logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("main")


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("==================================================")
    logger.info(" DICOM Converter API (Python) - Peak-Traffic Ready ")
    logger.info("==================================================")
    logger.info(f" Server Port: {settings.port}")
    logger.info(f" Orthanc Configured: {settings.is_orthanc_configured}")
    if settings.is_orthanc_configured:
        logger.info(f" Orthanc Base URL: {settings.orthanc_base_url}")
    dcmtk_tools = settings.check_dcmtk_tools()
    for tool, found in dcmtk_tools.items():
        logger.info(f" DCMTK Tool '{tool}': {'READY' if found else 'MISSING'}")

    await orthanc_client.startup()
    await worker_dispatcher.start()
    try:
        yield
    finally:
        await worker_dispatcher.stop()
        await orthanc_client.shutdown()


app = FastAPI(
    title="DICOM Converter API (Python)",
    description="Production-grade DICOM conversion & Orthanc PACS gateway powered by FastAPI, pydicom, and pynetdicom",
    version="2.1.0",
    docs_url="/docs",
    redoc_url="/redoc",
    lifespan=lifespan,
)


@app.middleware("http")
async def api_key_and_timing_middleware(request: Request, call_next):
    if settings.converter_api_key and request.url.path not in ("/health", "/api/v1/health"):
        provided = request.headers.get("X-API-Key", "")
        if provided != settings.converter_api_key:
            return JSONResponse(
                status_code=status.HTTP_401_UNAUTHORIZED,
                content={"error_code": "UNAUTHORIZED", "message": "Invalid or missing X-API-Key"},
            )

    start_time = time.time()
    response = await call_next(request)
    process_time = time.time() - start_time
    response.headers["X-Process-Time"] = f"{process_time:.4f}s"
    return response


cors_origins = settings.get_cors_origins_list()
if cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type", "X-API-Key"],
    )


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.error(f"Unhandled exception on {request.url.path}: {exc}", exc_info=True)
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"error_code": "INTERNAL_SERVER_ERROR", "message": str(exc)},
    )


app.include_router(health.router)
app.include_router(jobs.router)
app.include_router(convert.router)
app.include_router(send_to_orthanc.router)
app.include_router(proxy.router)

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app.main:app", host=settings.host, port=settings.port, reload=False)
