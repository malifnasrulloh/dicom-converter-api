import asyncio
import json
import logging
import os
import tempfile
from typing import List, Optional
from fastapi import APIRouter, File, Form, HTTPException, UploadFile, status
from app.config import settings
from app.models.job import SendToOrthancResponse
from app.models.orthanc import SendToOrthancFromURLsRequest
from app.services.conversion import sanitize_filename
from app.services.job_manager import job_manager
from app.services.worker_dispatcher import worker_dispatcher

logger = logging.getLogger("send-to-orthanc")
router = APIRouter(prefix="/api/v1", tags=["orthanc"])


def parse_keys_from_params_str(params_str: Optional[str]) -> List[str]:
    if not params_str:
        return []
    try:
        data = json.loads(params_str)
        if isinstance(data, dict):
            return data.get("keys", [])
    except Exception:
        pass
    return []


def _enforce_disk_guard():
    disk = settings.check_disk_space()
    if disk["critical"]:
        raise HTTPException(
            status_code=status.HTTP_507_INSUFFICIENT_STORAGE,
            detail=f"Server storage critical ({disk['free_gb']} GB / {disk['free_pct']}% free)",
        )


def validate_urls_batch(urls: List[str]):
    if len(urls) > settings.max_urls_per_study:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Too many URLs ({len(urls)} > max {settings.max_urls_per_study})",
        )
    for u in urls:
        err = settings.validate_url_allowed(u)
        if err:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"URL rejected ({u}): {err}",
            )


@router.post("/send-to-orthanc", response_model=SendToOrthancResponse, status_code=status.HTTP_202_ACCEPTED)
async def handle_send_to_orthanc(
    file: UploadFile = File(...),
    filetype: str = Form(...),
    parameters: Optional[str] = Form(None),
    orthanc_modify: Optional[str] = Form(None),
):
    if not settings.is_orthanc_configured:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Orthanc is not configured")

    _enforce_disk_guard()

    ft = filetype.strip().lower()
    if ft not in ["img", "pdf", "cda", "stl"]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid filetype. Must be one of: img, pdf, cda, stl",
        )

    keys = parse_keys_from_params_str(parameters)
    data_tmp_root = os.path.join(settings.get_writable_data_dir(), "tmp")
    os.makedirs(data_tmp_root, exist_ok=True)
    temp_dir = tempfile.mkdtemp(prefix="send_to_orthanc_", dir=data_tmp_root)
    clean_filename = sanitize_filename(file.filename or "input.bin")
    input_file_path = os.path.join(temp_dir, clean_filename)

    # Stream uploaded file to disk without holding entire payload in RAM
    with open(input_file_path, "wb") as f:
        while True:
            chunk = await file.read(1024 * 1024)
            if not chunk:
                break
            await asyncio.to_thread(f.write, chunk)

    job_id = job_manager.create_job(
        job_type="send_file",
        payload={
            "file_type": ft,
            "temp_dir": temp_dir,
            "input_file_path": input_file_path,
            "filename": clean_filename,
            "keys": keys,
        },
    )
    if not worker_dispatcher._tasks:
        await worker_dispatcher.start()
    worker_dispatcher.notify()

    return SendToOrthancResponse(status="success", job_id=job_id)


@router.post("/send-to-orthanc-from-urls", response_model=SendToOrthancResponse, status_code=status.HTTP_202_ACCEPTED)
async def handle_send_to_orthanc_from_urls(req: SendToOrthancFromURLsRequest):
    if not settings.is_orthanc_configured:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Orthanc is not configured")

    _enforce_disk_guard()

    ft = req.filetype.strip().lower()
    if ft not in ["img", "pdf", "cda", "stl"]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid filetype. Must be one of: img, pdf, cda, stl",
        )

    if not req.urls:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Missing urls parameter")

    validate_urls_batch(req.urls)

    keys = []
    if req.parameters and isinstance(req.parameters, dict):
        keys = req.parameters.get("keys", [])

    job_id = job_manager.create_job(
        job_type="send_urls",
        payload={
            "file_type": ft,
            "urls": req.urls,
            "keys": keys,
        },
    )
    if not worker_dispatcher._tasks:
        await worker_dispatcher.start()
    worker_dispatcher.notify()

    return SendToOrthancResponse(status="success", job_id=job_id)
