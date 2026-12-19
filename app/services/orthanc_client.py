import asyncio
import logging
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict, List, Optional
import httpx
from app.config import settings

logger = logging.getLogger("orthanc-client")


async def _stream_file_chunks(path: str, chunk_size: int = 1024 * 1024) -> AsyncIterator[bytes]:
    with open(path, "rb") as f:
        while True:
            chunk = await asyncio.to_thread(f.read, chunk_size)
            if not chunk:
                break
            yield chunk


class OrthancClient:
    def __init__(self):
        self._shared_client: Optional[httpx.AsyncClient] = None

    def _build_client(self) -> httpx.AsyncClient:
        auth = None
        if settings.orthanc_user and settings.orthanc_pass:
            auth = (settings.orthanc_user, settings.orthanc_pass)
        return httpx.AsyncClient(
            base_url=settings.orthanc_base_url,
            auth=auth,
            timeout=httpx.Timeout(120.0, connect=10.0),
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
        )

    async def startup(self):
        if self._shared_client is None and settings.is_orthanc_configured:
            self._shared_client = self._build_client()

    async def shutdown(self):
        if self._shared_client is not None:
            await self._shared_client.aclose()
            self._shared_client = None

    @asynccontextmanager
    async def _client_ctx(self):
        if self._shared_client is not None and not self._shared_client.is_closed:
            yield self._shared_client
        else:
            async with self._build_client() as temp_client:
                yield temp_client

    async def upload_instance(self, dcm_path: str) -> Dict[str, Any]:
        if not settings.is_orthanc_configured:
            raise RuntimeError("Orthanc is not configured")

        async with self._client_ctx() as client:
            resp = await client.post(
                "/instances",
                content=_stream_file_chunks(dcm_path),
                headers={"Content-Type": "application/dicom"},
            )
            resp.raise_for_status()
            return resp.json()

    async def find_study_by_accession(
        self, accession_number: str, retries: int = 1, delay_sec: float = 0.3
    ) -> Optional[str]:
        if not settings.is_orthanc_configured or not accession_number:
            return None

        clean_acsn = accession_number.strip()
        async with self._client_ctx() as client:
            for attempt in range(1, retries + 1):
                try:
                    resp = await client.post(
                        "/tools/find",
                        json={"Level": "Study", "Query": {"AccessionNumber": clean_acsn}},
                    )
                    if resp.status_code == 200:
                        studies = resp.json()
                        if studies and len(studies) > 0:
                            study_id = studies[0]
                            logger.info(
                                f"find_study_by_accession: Found study_id={study_id} "
                                f"for ACSN={clean_acsn} (attempt {attempt}/{retries})"
                            )
                            return study_id
                except Exception as e:
                    logger.warning(f"find_study_by_accession attempt {attempt} failed: {e}")

                if attempt < retries:
                    await asyncio.sleep(delay_sec)
            return None

    async def find_patient_studies(self, patient_id: str) -> List[Dict[str, Any]]:
        if not settings.is_orthanc_configured:
            return []

        async with self._client_ctx() as client:
            resp = await client.post(
                "/tools/find",
                json={"Level": "Study", "Query": {"PatientID": patient_id}},
            )
            if resp.status_code == 200:
                study_ids = resp.json()
                results = []
                for s_id in study_ids:
                    s_resp = await client.get(f"/studies/{s_id}")
                    if s_resp.status_code == 200:
                        results.append(s_resp.json())
                return results
            return []

    async def get_instance(self, instance_id: str) -> Optional[Dict[str, Any]]:
        if not settings.is_orthanc_configured or not instance_id:
            return None
        async with self._client_ctx() as client:
            resp = await client.get(f"/instances/{instance_id}")
            if resp.status_code == 200:
                return resp.json()
            return None

    async def find_study_by_sop_instance_uid(
        self, sop_instance_uid: str, retries: int = 10, delay_sec: float = 0.3
    ) -> Optional[str]:
        if not settings.is_orthanc_configured or not sop_instance_uid:
            return None

        clean_uid = sop_instance_uid.strip()
        async with self._client_ctx() as client:
            for attempt in range(1, retries + 1):
                try:
                    resp = await client.post(
                        "/tools/find",
                        json={"Level": "Instance", "Query": {"SOPInstanceUID": clean_uid}},
                    )
                    if resp.status_code == 200:
                        instances = resp.json()
                        if instances and len(instances) > 0:
                            inst_id = instances[0]
                            inst_resp = await client.get(f"/instances/{inst_id}")
                            if inst_resp.status_code == 200:
                                study_id = inst_resp.json().get("ParentStudy")
                                if study_id:
                                    return study_id
                except Exception as e:
                    logger.warning(f"find_study_by_sop_instance_uid attempt {attempt} failed: {e}")

                if attempt < retries:
                    await asyncio.sleep(delay_sec)
            return None

    async def modify_study(self, study_id: str, modify_payload: Dict[str, Any]) -> Dict[str, Any]:
        if not settings.is_orthanc_configured:
            raise RuntimeError("Orthanc is not configured")

        async with self._client_ctx() as client:
            resp = await client.post(f"/studies/{study_id}/modify", json=modify_payload)
            resp.raise_for_status()
            return resp.json()

    async def enqueue_study_preview(self, study_id: str) -> Optional[Dict[str, Any]]:
        """Trigger Orthanc Python plugin /simrs-sync/enqueue-study after /modify."""
        if not settings.is_orthanc_configured or not study_id:
            return None
        try:
            async with self._client_ctx() as client:
                resp = await client.post("/simrs-sync/enqueue-study", json={"study_id": study_id})
                if resp.status_code == 200:
                    return resp.json()
        except Exception as e:
            logger.warning(f"enqueue_study_preview failed for {study_id}: {e}")
        return None

    async def is_study_from_webapps(self, study_id: str) -> bool:
        """Check whether an Orthanc study originated from dicom-converter-api (SOURCE_WEBAPPS)."""
        if not settings.is_orthanc_configured or not study_id:
            return False
        try:
            async with self._client_ctx() as client:
                s_resp = await client.get(f"/studies/{study_id}")
                if s_resp.status_code != 200:
                    return False
                series_list = s_resp.json().get("Series") or []
                if not series_list:
                    return False
                ser_resp = await client.get(f"/series/{series_list[0]}")
                if ser_resp.status_code != 200:
                    return False
                inst_list = ser_resp.json().get("Instances") or []
                if not inst_list:
                    return False
                t_resp = await client.get(f"/instances/{inst_list[0]}/simplified-tags")
                if t_resp.status_code != 200:
                    return False
                tags = t_resp.json()
                comments = str(tags.get("ImageComments", "")).upper()
                sec_mfg = str(tags.get("SecondaryCaptureDeviceManufacturer", "")).upper()
                return "SOURCE_WEBAPPS" in comments or "SIMRS" in sec_mfg or "CONVERTER" in sec_mfg
        except Exception as e:
            logger.warning(f"is_study_from_webapps check failed for {study_id}: {e}")
            return False

    async def send_study_to_modality(self, study_id: str, modality_ae: str) -> bool:
        if not settings.is_orthanc_configured:
            return False

        async with self._client_ctx() as client:
            resp = await client.post(f"/modalities/{modality_ae}/store", content=study_id)
            return resp.status_code == 200


orthanc_client = OrthancClient()
