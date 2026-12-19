from fastapi import APIRouter
from app.config import settings
from app.services.job_manager import job_manager

router = APIRouter()


@router.get("/health")
@router.get("/api/v1/health")
async def health_check():
    dcmtk_status = settings.check_dcmtk_tools()
    all_tools_ready = all(dcmtk_status.values())
    disk = settings.check_disk_space()

    overall_status = "ok"
    if not all_tools_ready or disk["critical"]:
        overall_status = "degraded"

    return {
        "status": overall_status,
        "orthanc_configured": settings.is_orthanc_configured,
        "orthanc_base_url": settings.orthanc_base_url if settings.is_orthanc_configured else None,
        "dcmtk_tools": dcmtk_status,
        "disk": disk,
        "job_stats": job_manager.get_stats(),
    }
