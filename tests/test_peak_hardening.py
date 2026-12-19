import asyncio
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from httpx import ASGITransport, AsyncClient
from PIL import Image

from app.config import settings
from app.main import app
from app.services.conversion import convert_img
from app.services.job_manager import JobManager
from app.services.worker_dispatcher import worker_dispatcher


class TestDicomConverterPeakHardening(unittest.TestCase):
    def test_job_manager_sqlite_persistence_and_crash_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "jobs.db")
            jm1 = JobManager(db_path=db_path)
            jid = jm1.create_job(job_type="send_urls", payload={"file_type": "img", "urls": ["http://localhost/a.png"], "keys": []})

            claimed = jm1.claim_next_pending_job()
            self.assertIsNotNone(claimed)
            self.assertEqual(claimed["id"], jid)
            self.assertEqual(jm1.get_job(jid)["status"], "processing")

            # Simulate restart with a brand new JobManager instance pointing to the same SQLite DB
            jm2 = JobManager(db_path=db_path)
            recovered = jm2.recover_interrupted_jobs()
            self.assertEqual(recovered, 1)
            self.assertEqual(jm2.get_job(jid)["status"], "pending")

            reclaimed = jm2.claim_next_pending_job()
            self.assertEqual(reclaimed["id"], jid)

    def test_batch_aggregation_partial_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            jm = JobManager(db_path=os.path.join(tmp, "jobs.db"))
            j1 = jm.create_job(job_type="orchestrate_item", payload={"accession_number": "A1"})
            j2 = jm.create_job(job_type="orchestrate_item", payload={"accession_number": "A2"})
            batch_id = jm.create_batch([j1, j2])

            jm.update_job(j1, "completed", progress=100, result={"study_id": "S1", "cstore_status": "sent"})
            jm.update_job(j2, "failed", error="C-STORE failed", result={"study_id": "S2", "cstore_status": "failed"})

            batch = jm.get_batch(batch_id)
            self.assertEqual(batch["status"], "partial")
            self.assertEqual(batch["progress"], 100)
            self.assertEqual(batch["counts"]["completed"], 1)
            self.assertEqual(batch["counts"]["failed"], 1)

    def test_parallel_png_conversion_no_temp_collision(self):
        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                png1 = os.path.join(tmp, "one.png")
                png2 = os.path.join(tmp, "two.png")
                out1 = os.path.join(tmp, "out1.dcm")
                out2 = os.path.join(tmp, "out2.dcm")
                Image.new("RGB", (64, 64), color=(255, 0, 0)).save(png1, "PNG")
                Image.new("RGB", (64, 64), color=(0, 255, 0)).save(png2, "PNG")

                await asyncio.gather(
                    convert_img(png1, out1, tmp, "one.png", ["PatientID=P1"]),
                    convert_img(png2, out2, tmp, "two.png", ["PatientID=P2"]),
                )
                self.assertTrue(os.path.exists(out1))
                self.assertTrue(os.path.exists(out2))
                # SeriesNumber=1 must be set automatically for SATUSEHAT dicom-router
                import pydicom
                self.assertEqual(str(pydicom.dcmread(out1, stop_before_pixels=True).SeriesNumber), "1")
                self.assertEqual(str(pydicom.dcmread(out2, stop_before_pixels=True).SeriesNumber), "1")
                # Explicit SeriesNumber must NOT be overwritten
                out3 = os.path.join(tmp, "out3.dcm")
                await convert_img(png1, out3, tmp, "one.png", ["PatientID=P3", "SeriesNumber=7"])
                self.assertEqual(str(pydicom.dcmread(out3, stop_before_pixels=True).SeriesNumber), "7")
                # Intermediate BMPs must be cleaned up
                bmps = [f for f in os.listdir(tmp) if f.endswith("_converted.bmp")]
                self.assertEqual(bmps, [])

        asyncio.run(_run())

    def test_api_endpoints_ssrf_disk_guard_modify_and_orchestrate(self):
        async def _run():
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                # Health exposes disk metrics
                h_resp = await client.get("/health")
                self.assertEqual(h_resp.status_code, 200)
                self.assertIn("disk", h_resp.json())

                # SSRF blocked when Orthanc configured
                with patch.object(settings, "orthanc_url", "http://orthanc"):
                    ssrf_resp = await client.post(
                        "/api/v1/send-to-orthanc-from-urls",
                        json={"filetype": "img", "urls": ["http://169.254.169.254/latest/meta-data/"]},
                    )
                    self.assertEqual(ssrf_resp.status_code, 400)
                    self.assertIn("ALLOWED_URL_HOSTS", ssrf_resp.json()["detail"])

                    # Disk critical returns 507
                    with patch.object(
                        type(settings),
                        "check_disk_space",
                        return_value={"path": "/tmp", "free_gb": 0.5, "free_pct": 1.0, "warning": True, "critical": True},
                    ):
                        disk_resp = await client.post(
                            "/api/v1/send-to-orthanc-from-urls",
                            json={"filetype": "img", "urls": ["http://localhost/test.png"]},
                        )
                        self.assertEqual(disk_resp.status_code, 507)

                    # Real /studies/{id}/modify forces KeepSource=False even if client sends True
                    # and skips enqueue_study_preview for SOURCE_WEBAPPS studies
                    with (
                        patch("app.routers.proxy.orthanc_client.modify_study", new=AsyncMock(return_value={"ID": "NEW_STU"})) as mod_mock,
                        patch("app.routers.proxy.orthanc_client.is_study_from_webapps", new=AsyncMock(return_value=False)),
                        patch("app.routers.proxy.orthanc_client.enqueue_study_preview", new=AsyncMock(return_value={"status": "ok"})) as enq_mock,
                    ):
                        m_resp = await client.post(
                            "/api/v1/studies/OLD_STU/modify",
                            json={"Replace": {"AccessionNumber": "ACSN123"}, "KeepSource": True},
                        )
                        self.assertEqual(m_resp.status_code, 200)
                        self.assertEqual(m_resp.json()["study_id"], "NEW_STU")
                        mod_mock.assert_awaited_once()
                        sent_payload = mod_mock.await_args.args[1]
                        self.assertFalse(sent_payload["KeepSource"])
                        enq_mock.assert_awaited_once_with("NEW_STU")

                    with (
                        patch("app.routers.proxy.orthanc_client.modify_study", new=AsyncMock(return_value={"ID": "WEB_STU"})),
                        patch("app.routers.proxy.orthanc_client.is_study_from_webapps", new=AsyncMock(return_value=True)),
                        patch("app.routers.proxy.orthanc_client.enqueue_study_preview", new=AsyncMock()) as enq_skip_mock,
                    ):
                        m_resp2 = await client.post(
                            "/api/v1/studies/OLD_WEB/modify",
                            json={"Replace": {"StudyDescription": "X"}, "KeepSource": True},
                        )
                        self.assertEqual(m_resp2.status_code, 200)
                        enq_skip_mock.assert_not_awaited()

                    # Orchestrate batch enqueue + status lookup
                    with (
                        patch.object(worker_dispatcher, "start", new=AsyncMock()),
                        patch.object(worker_dispatcher, "notify"),
                    ):
                        o_resp = await client.post(
                            "/api/v1/orchestrate/upload-and-send",
                            json={
                                "target_ae": "DCMROUTER",
                                "items": [
                                    {
                                        "accession_number": "ACSN1",
                                        "filetype": "img",
                                        "urls": ["http://localhost/webapps/radiologi/pages/upload/1.png"],
                                        "parameters": {"keys": ["PatientID=111", "AccessionNumber=ACSN1"]},
                                    }
                                ],
                            },
                        )
                        self.assertEqual(o_resp.status_code, 202)
                        b_id = o_resp.json()["batch_id"]
                        b_resp = await client.get(f"/api/v1/orchestrate/batches/{b_id}")
                        self.assertEqual(b_resp.status_code, 200)
                        self.assertEqual(b_resp.json()["total"], 1)

                # Optional API key middleware
                with patch.object(settings, "converter_api_key", "secret-key"):
                    unauth = await client.post("/api/v1/studies/find-by-acsn", json={"accession_number": "X"})
                    self.assertEqual(unauth.status_code, 401)
                    # /health remains exempt
                    ok_h = await client.get("/health")
                    self.assertEqual(ok_h.status_code, 200)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
