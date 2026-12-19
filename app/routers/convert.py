import asyncio
import os
import shutil
import tempfile
from typing import Optional
from fastapi import APIRouter, BackgroundTasks, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from app.models.convert import Cda2DcmRequest, Img2DcmRequest, Pdf2DcmRequest, Stl2DcmRequest
from app.services.conversion import convert_cda, convert_img, convert_pdf, convert_stl, sanitize_filename

router = APIRouter(prefix="/api/v1/convert", tags=["convert"])


async def _stream_upload_to_disk(upload: UploadFile, dest_path: str):
    with open(dest_path, "wb") as f:
        while True:
            chunk = await upload.read(1024 * 1024)
            if not chunk:
                break
            await asyncio.to_thread(f.write, chunk)


@router.post("/img2dcm")
async def handle_img2dcm(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    parameters: Optional[str] = Form(None),
):
    keys = []
    if parameters:
        try:
            req_data = Img2DcmRequest.model_validate_json(parameters)
            keys = req_data.keys
        except Exception:
            pass

    temp_dir = tempfile.mkdtemp(prefix="img2dcm_")
    clean_name = sanitize_filename(file.filename or "input.jpg")
    input_path = os.path.join(temp_dir, clean_name)
    output_path = os.path.join(temp_dir, "output.dcm")

    try:
        await _stream_upload_to_disk(file, input_path)
        await convert_img(input_path, output_path, temp_dir, clean_name, keys)
        background_tasks.add_task(shutil.rmtree, temp_dir, True)
        return FileResponse(output_path, media_type="application/dicom", filename="output.dcm")
    except Exception as e:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/pdf2dcm")
async def handle_pdf2dcm(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    parameters: Optional[str] = Form(None),
):
    keys = []
    if parameters:
        try:
            req_data = Pdf2DcmRequest.model_validate_json(parameters)
            keys = req_data.keys
        except Exception:
            pass

    temp_dir = tempfile.mkdtemp(prefix="pdf2dcm_")
    clean_name = sanitize_filename(file.filename or "input.pdf")
    input_path = os.path.join(temp_dir, clean_name)
    output_path = os.path.join(temp_dir, "output.dcm")

    try:
        await _stream_upload_to_disk(file, input_path)
        await convert_pdf(input_path, output_path, keys)
        background_tasks.add_task(shutil.rmtree, temp_dir, True)
        return FileResponse(output_path, media_type="application/dicom", filename="output.dcm")
    except Exception as e:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/cda2dcm")
async def handle_cda2dcm(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    parameters: Optional[str] = Form(None),
):
    keys = []
    if parameters:
        try:
            req_data = Cda2DcmRequest.model_validate_json(parameters)
            keys = req_data.keys
        except Exception:
            pass

    temp_dir = tempfile.mkdtemp(prefix="cda2dcm_")
    clean_name = sanitize_filename(file.filename or "input.xml")
    input_path = os.path.join(temp_dir, clean_name)
    output_path = os.path.join(temp_dir, "output.dcm")

    try:
        await _stream_upload_to_disk(file, input_path)
        await convert_cda(input_path, output_path, keys)
        background_tasks.add_task(shutil.rmtree, temp_dir, True)
        return FileResponse(output_path, media_type="application/dicom", filename="output.dcm")
    except Exception as e:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/stl2dcm")
async def handle_stl2dcm(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    parameters: Optional[str] = Form(None),
):
    keys = []
    if parameters:
        try:
            req_data = Stl2DcmRequest.model_validate_json(parameters)
            keys = req_data.keys
        except Exception:
            pass

    temp_dir = tempfile.mkdtemp(prefix="stl2dcm_")
    clean_name = sanitize_filename(file.filename or "input.stl")
    input_path = os.path.join(temp_dir, clean_name)
    output_path = os.path.join(temp_dir, "output.dcm")

    try:
        await _stream_upload_to_disk(file, input_path)
        await convert_stl(input_path, output_path, keys)
        background_tasks.add_task(shutil.rmtree, temp_dir, True)
        return FileResponse(output_path, media_type="application/dicom", filename="output.dcm")
    except Exception as e:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise HTTPException(status_code=500, detail=str(e))
