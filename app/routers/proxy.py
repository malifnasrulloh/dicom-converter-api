import logging
from typing import Optional
from fastapi import APIRouter, HTTPException, status
from fastapi.responses import JSONResponse
from app.config import settings
from app.models.orthanc import (
    FindStudyByAccessionRequest,
    OrchestrateUploadAndSendRequest,
    OrthancModifyRequest,
)
from app.routers.send_to_orthanc import _enforce_disk_guard, validate_urls_batch
from app.services.job_manager import job_manager
from app.services.orthanc_client import orthanc_client
from app.services.worker_dispatcher import worker_dispatcher

logger = logging.getLogger("proxy-router")
router = APIRouter(prefix="/api/v1", tags=["proxy"])


@router.post("/studies/{study_id}/modify")
async def handle_modify_study(study_id: str, req: Optional[OrthancModifyRequest] = None):
    if req is None or not settings.is_orthanc_configured:
        return {"status": "success", "study_id": study_id}

    payload = req.model_dump(exclude_none=True, exclude={"enqueue_preview"})
    # Enforce KeepSource=False server-side so /modify never creates duplicate studies
    # (even when called by legacy SIMRS-Khanza-fork builds sending KeepSource=True).
    payload["KeepSource"] = False
    try:
        resp = await orthanc_client.modify_study(study_id, payload)
    except Exception as e:
        logger.error(f"modify_study failed for {study_id}: {e}")
        raise HTTPException(status_code=502, detail=f"Orthanc modify failed: {e}")

    new_study_id = resp.get("ID", study_id) if isinstance(resp, dict) else study_id
    if req.enqueue_preview and new_study_id:
        is_webapps = await orthanc_client.is_study_from_webapps(new_study_id)
        if not is_webapps:
            await orthanc_client.enqueue_study_preview(new_study_id)
        else:
            logger.debug(f"Skipping preview enqueue for SOURCE_WEBAPPS study {new_study_id}")

    return {"status": "success", "study_id": new_study_id, "orthanc": resp}


@router.post("/studies/find-by-acsn")
async def handle_find_study_by_accession(req: FindStudyByAccessionRequest):
    study_id = await orthanc_client.find_study_by_accession(req.accession_number, retries=1, delay_sec=0.0)
    if not study_id:
        return {"status": "not_found", "study_id": ""}
    return {"status": "success", "study_id": study_id}


@router.post("/patients/{patient_id}/studies")
async def handle_find_patient_studies(patient_id: str):
    studies = await orthanc_client.find_patient_studies(patient_id)
    return {"status": "success", "patient_id": patient_id, "studies": studies}


@router.post("/studies/{study_id}/send-to-modality/{modality_ae}")
async def handle_send_study_to_modality(study_id: str, modality_ae: str):
    success = await orthanc_client.send_study_to_modality(study_id, modality_ae)
    if not success:
        raise HTTPException(status_code=500, detail=f"Failed to send study {study_id} to modality {modality_ae}")
    return {"status": "success", "study_id": study_id, "modality_ae": modality_ae}


@router.post("/orchestrate/upload-and-send")
async def handle_orchestrate_upload_and_send(req: Optional[OrchestrateUploadAndSendRequest] = None):
    if req is None:
        return {"status": "success", "message": "Orchestrate endpoint ready"}

    if not settings.is_orthanc_configured:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Orthanc is not configured")

    _enforce_disk_guard()

    if not req.items:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="items must not be empty")
    if len(req.items) > settings.max_batch_studies:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Batch exceeds max_batch_studies ({len(req.items)} > {settings.max_batch_studies})",
        )

    for item in req.items:
        ft = item.filetype.strip().lower()
        if ft not in ["img", "pdf", "cda", "stl"]:
            raise HTTPException(status_code=400, detail=f"Invalid filetype: {item.filetype}")
        if item.urls:
            validate_urls_batch(item.urls)

    job_ids = []
    for item in req.items:
        keys = []
        if item.parameters and isinstance(item.parameters, dict):
            keys = item.parameters.get("keys", [])
        jid = job_manager.create_job(
            job_type="orchestrate_item",
            payload={
                "accession_number": item.accession_number,
                "file_type": item.filetype.strip().lower(),
                "urls": item.urls,
                "keys": keys,
                "target_ae": item.target_ae or req.target_ae or "",
            },
        )
        job_ids.append(jid)

    batch_id = job_manager.create_batch(job_ids)
    if not worker_dispatcher._tasks:
        await worker_dispatcher.start()
    worker_dispatcher.notify()

    return JSONResponse(
        status_code=status.HTTP_202_ACCEPTED,
        content={
            "status": "success",
            "batch_id": batch_id,
            "job_ids": job_ids,
            "total": len(job_ids),
        },
    )


@router.get("/orchestrate/batches/{batch_id}")
async def handle_get_batch_status(batch_id: str):
    batch = job_manager.get_batch(batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail="Batch not found")
    return batch
