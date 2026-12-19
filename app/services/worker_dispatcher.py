import asyncio
import logging
import os
import shutil
import tempfile
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import httpx
from pydicom.uid import generate_uid

from app.config import settings
from app.services.conversion import (
    convert_cda,
    convert_img,
    convert_pdf,
    convert_stl,
    get_dcm_sop_instance_uid,
    sanitize_filename,
)
from app.services.dicom_sender import send_dicom_cstore
from app.services.job_manager import job_manager
from app.services.orthanc_client import orthanc_client

logger = logging.getLogger("worker-dispatcher")


def extract_accession_from_keys(keys: Optional[List[str]]) -> str:
    if not keys:
        return ""
    for k in keys:
        if k and "=" in k:
            tag, val = k.split("=", 1)
            clean_tag = tag.strip().lower()
            if clean_tag in ["accessionnumber", "0008,0050", "(0008,0050)"]:
                return val.strip()
    return ""


async def _convert_by_type(
    file_type: str,
    input_path: str,
    output_path: str,
    temp_dir: str,
    filename: str,
    keys: List[str],
    study_uid: Optional[str] = None,
    series_uid: Optional[str] = None,
    inst_num: Optional[int] = None,
):
    if file_type == "img":
        await convert_img(
            input_path,
            output_path,
            temp_dir,
            filename,
            keys,
            study_instance_uid=study_uid,
            series_instance_uid=series_uid,
            instance_number=inst_num,
        )
    elif file_type == "pdf":
        await convert_pdf(
            input_path,
            output_path,
            keys,
            study_instance_uid=study_uid,
            series_instance_uid=series_uid,
            instance_number=inst_num,
        )
    elif file_type == "cda":
        await convert_cda(
            input_path,
            output_path,
            keys,
            study_instance_uid=study_uid,
            series_instance_uid=series_uid,
            instance_number=inst_num,
        )
    elif file_type == "stl":
        await convert_stl(
            input_path,
            output_path,
            keys,
            study_instance_uid=study_uid,
            series_instance_uid=series_uid,
            instance_number=inst_num,
        )
    else:
        raise ValueError(f"Unsupported filetype: {file_type}")


class WorkerDispatcher:
    def __init__(self):
        self._wake = asyncio.Event()
        self._stop = False
        self._tasks: List[asyncio.Task] = []
        self._dcmtk_sem: Optional[asyncio.Semaphore] = None
        self._download_sem: Optional[asyncio.Semaphore] = None
        self._cstore_sem: Optional[asyncio.Semaphore] = None
        self._http_client: Optional[httpx.AsyncClient] = None

    def notify(self):
        self._wake.set()

    async def start(self):
        if self._tasks:
            return
        self._stop = False
        self._dcmtk_sem = asyncio.Semaphore(max(1, settings.dcmtk_concurrency))
        self._download_sem = asyncio.Semaphore(max(1, settings.url_download_concurrency))
        self._cstore_sem = asyncio.Semaphore(max(1, settings.cstore_concurrency))
        self._http_client = httpx.AsyncClient(
            timeout=httpx.Timeout(60.0, connect=10.0),
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
        )
        job_manager.recover_interrupted_jobs()
        for i in range(max(1, settings.worker_count)):
            self._tasks.append(asyncio.create_task(self._worker_loop(i), name=f"converter-worker-{i}"))
        self._tasks.append(asyncio.create_task(self._cleanup_loop(), name="converter-cleanup"))
        self.notify()
        logger.info(
            f"WorkerDispatcher started ({settings.worker_count} workers, "
            f"dcmtk_sem={settings.dcmtk_concurrency}, dl_sem={settings.url_download_concurrency}, "
            f"cstore_sem={settings.cstore_concurrency})"
        )

    async def stop(self):
        self._stop = True
        self._wake.set()
        for t in self._tasks:
            t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        if self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None

    async def _cleanup_loop(self):
        while not self._stop:
            try:
                await asyncio.sleep(3600)
                removed = await asyncio.to_thread(job_manager.cleanup_expired_jobs)
                if removed:
                    logger.info(f"Cleaned up {removed} expired job(s)")
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning(f"Cleanup error: {e}")

    async def _worker_loop(self, worker_id: int):
        while not self._stop:
            try:
                job = await asyncio.to_thread(job_manager.claim_next_pending_job)
                if job is None:
                    self._wake.clear()
                    # Re-check once before waiting to avoid lost wakeups
                    job = await asyncio.to_thread(job_manager.claim_next_pending_job)
                    if job is None:
                        try:
                            await asyncio.wait_for(self._wake.wait(), timeout=2.0)
                        except asyncio.TimeoutError:
                            pass
                        continue
                await self._execute_job(job)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Worker-{worker_id} loop exception: {e}", exc_info=True)

    async def _execute_job(self, job: Dict[str, Any]):
        job_id = job["id"]
        job_type = job["job_type"]
        payload = job["payload"]
        try:
            if job_type == "send_file":
                await self._run_send_file(job_id, payload)
            elif job_type == "send_urls":
                await self._run_send_urls(job_id, payload)
            elif job_type == "orchestrate_item":
                await self._run_orchestrate_item(job_id, payload)
            else:
                raise ValueError(f"Unknown job_type: {job_type}")
        except Exception as e:
            logger.error(f"Job {job_id} ({job_type}) failed: {e}")
            job_manager.update_job(job_id, "failed", error=str(e))

    async def _upload_dcm_to_orthanc(self, dcm_path: str, sop_uid: str) -> tuple[Dict[str, Any], str]:
        if settings.use_cstore_upload:
            host = urlparse(settings.orthanc_url).hostname or "orthanc"
            async with self._cstore_sem:
                success = await asyncio.to_thread(
                    send_dicom_cstore,
                    dcm_path,
                    host,
                    settings.orthanc_dicom_port,
                    settings.orthanc_aet,
                )
            if not success:
                raise RuntimeError("pynetdicom C-STORE transfer failed")
            upload_resp = {
                "Status": "Success",
                "Protocol": "DICOM C-STORE",
                "TargetAET": settings.orthanc_aet,
            }
            study_id = ""
            if sop_uid:
                study_id = await orthanc_client.find_study_by_sop_instance_uid(
                    sop_uid, retries=10, delay_sec=0.4
                ) or ""
            return upload_resp, study_id

        upload_resp = await orthanc_client.upload_instance(dcm_path)
        study_id = upload_resp.get("ParentStudy", "") if isinstance(upload_resp, dict) else ""
        return upload_resp, study_id

    async def _run_send_file(self, job_id: str, payload: Dict[str, Any]):
        temp_dir = payload["temp_dir"]
        file_type = payload["file_type"]
        input_path = payload["input_file_path"]
        filename = payload["filename"]
        keys = payload.get("keys", [])

        try:
            output_path = os.path.join(temp_dir, "output.dcm")
            job_manager.update_job(job_id, "processing", progress=25)
            async with self._dcmtk_sem:
                await _convert_by_type(file_type, input_path, output_path, temp_dir, filename, keys)

            sop_uid = await asyncio.to_thread(get_dcm_sop_instance_uid, output_path)
            job_manager.update_job(job_id, "processing", progress=65)

            upload_resp, study_id = await self._upload_dcm_to_orthanc(output_path, sop_uid)
            acsn = extract_accession_from_keys(keys)
            if not study_id and acsn:
                study_id = await orthanc_client.find_study_by_accession(acsn, retries=5, delay_sec=0.4) or ""

            job_manager.update_job(
                job_id,
                "completed",
                progress=100,
                result={
                    "upload": upload_resp,
                    "study_id": study_id,
                    "accession_number": acsn,
                    "sop_instance_uid": sop_uid,
                },
            )
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    async def _download_and_convert_one(
        self,
        idx: int,
        url_str: str,
        file_type: str,
        temp_dir: str,
        keys: List[str],
        batch_study_uid: str,
        batch_series_uid: str,
    ) -> Dict[str, Any]:
        parsed = urlparse(url_str)
        base_name = os.path.basename(parsed.path) or f"image_{idx}.jpg"
        clean_name = sanitize_filename(base_name)
        input_path = os.path.join(temp_dir, f"{idx}_{clean_name}")
        output_path = os.path.join(temp_dir, f"output_{idx}.dcm")

        async with self._download_sem:
            async with self._http_client.stream("GET", url_str) as resp:
                resp.raise_for_status()
                with open(input_path, "wb") as f:
                    async for chunk in resp.aiter_bytes(chunk_size=262144):
                        await asyncio.to_thread(f.write, chunk)

        async with self._dcmtk_sem:
            await _convert_by_type(
                file_type,
                input_path,
                output_path,
                temp_dir,
                clean_name,
                keys,
                study_uid=batch_study_uid,
                series_uid=batch_series_uid,
                inst_num=idx + 1,
            )

        sop_uid = await asyncio.to_thread(get_dcm_sop_instance_uid, output_path)
        upload_resp, study_id = await self._upload_dcm_to_orthanc(output_path, sop_uid)
        return {"upload_resp": upload_resp, "study_id": study_id, "sop_uid": sop_uid}

    async def _run_send_urls(self, job_id: str, payload: Dict[str, Any]):
        file_type = payload["file_type"]
        urls = payload["urls"]
        keys = payload.get("keys", [])
        data_tmp_root = os.path.join(settings.get_writable_data_dir(), "tmp")
        os.makedirs(data_tmp_root, exist_ok=True)
        temp_dir = tempfile.mkdtemp(prefix=f"urls_{job_id[:8]}_", dir=data_tmp_root)

        try:
            job_manager.update_job(job_id, "processing", progress=20)
            batch_study_uid = generate_uid()
            batch_series_uid = generate_uid()

            tasks = [
                self._download_and_convert_one(
                    idx, url_str, file_type, temp_dir, keys, batch_study_uid, batch_series_uid
                )
                for idx, url_str in enumerate(urls)
            ]
            results = await asyncio.gather(*tasks)

            if not results:
                raise RuntimeError("No instances uploaded")

            last_res = results[-1]
            acsn = extract_accession_from_keys(keys)
            resolved_study_id = last_res["study_id"]
            if not resolved_study_id and acsn:
                resolved_study_id = await orthanc_client.find_study_by_accession(
                    acsn, retries=5, delay_sec=0.4
                ) or ""

            job_manager.update_job(
                job_id,
                "completed",
                progress=100,
                result={
                    "upload": last_res["upload_resp"],
                    "study_id": resolved_study_id,
                    "accession_number": acsn,
                    "sop_instance_uid": last_res["sop_uid"],
                    "uploaded_count": len(results),
                },
            )
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    async def _run_orchestrate_item(self, job_id: str, payload: Dict[str, Any]):
        acsn = (payload.get("accession_number") or "").strip() or extract_accession_from_keys(
            payload.get("keys", [])
        )
        target_ae = (payload.get("target_ae") or "").strip()
        urls = payload.get("urls") or []
        file_type = payload.get("file_type", "img")
        keys = payload.get("keys", [])

        study_id = ""
        upload_status = "skipped_existing"

        if acsn:
            study_id = await orthanc_client.find_study_by_accession(acsn, retries=1, delay_sec=0.0) or ""

        if not study_id:
            if not urls:
                job_manager.update_job(
                    job_id,
                    "failed",
                    error="Study not found in Orthanc and no urls provided",
                    result={
                        "accession_number": acsn,
                        "study_id": "",
                        "upload_status": "not_found",
                        "cstore_status": "skipped",
                        "error_stage": "orthanc_lookup",
                    },
                )
                return

            data_tmp_root = os.path.join(settings.get_writable_data_dir(), "tmp")
            os.makedirs(data_tmp_root, exist_ok=True)
            temp_dir = tempfile.mkdtemp(prefix=f"orch_{job_id[:8]}_", dir=data_tmp_root)
            try:
                batch_study_uid = generate_uid()
                batch_series_uid = generate_uid()
                results = await asyncio.gather(
                    *[
                        self._download_and_convert_one(
                            idx, u, file_type, temp_dir, keys, batch_study_uid, batch_series_uid
                        )
                        for idx, u in enumerate(urls)
                    ]
                )
                study_id = results[-1]["study_id"]
                if not study_id and acsn:
                    study_id = await orthanc_client.find_study_by_accession(acsn, retries=3, delay_sec=0.3) or ""
                upload_status = "uploaded"
            except Exception as e:
                job_manager.update_job(
                    job_id,
                    "failed",
                    error=str(e),
                    result={
                        "accession_number": acsn,
                        "study_id": "",
                        "upload_status": "failed",
                        "cstore_status": "skipped",
                        "error_stage": "convert_or_upload",
                    },
                )
                return
            finally:
                shutil.rmtree(temp_dir, ignore_errors=True)

        cstore_status = "skipped"
        if target_ae:
            job_manager.update_job(job_id, "processing", progress=80)
            async with self._cstore_sem:
                ok = await orthanc_client.send_study_to_modality(study_id, target_ae)
            if not ok:
                job_manager.update_job(
                    job_id,
                    "failed",
                    error=f"Failed to send study {study_id} to {target_ae}",
                    result={
                        "accession_number": acsn,
                        "study_id": study_id,
                        "upload_status": upload_status,
                        "cstore_status": "failed",
                        "error_stage": "cstore_modality",
                    },
                )
                return
            cstore_status = "sent"

        job_manager.update_job(
            job_id,
            "completed",
            progress=100,
            result={
                "accession_number": acsn,
                "study_id": study_id,
                "upload_status": upload_status,
                "cstore_status": cstore_status,
                "error_stage": None,
            },
        )


worker_dispatcher = WorkerDispatcher()
