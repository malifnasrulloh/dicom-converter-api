import asyncio
import logging
import os
import re
import uuid
from typing import List, Optional
from PIL import Image
import pydicom

logger = logging.getLogger("conversion-service")


def sanitize_filename(filename: str) -> str:
    """Sanitize user-uploaded filename to prevent directory traversal and null byte injections."""
    if not filename:
        return "unnamed_file"
    clean = os.path.basename(filename)
    clean = re.sub(r'[\x00-\x1f\x7f]', '', clean)
    clean = re.sub(r'[^a-zA-Z0-9_\-\.]', '_', clean)
    return clean or "unnamed_file"


async def run_dcmtk_tool(tool: str, args: List[str], timeout: float = 60.0) -> None:
    logger.info(f"Executing DCMTK tool {tool} with {len(args)} arguments")
    proc = await asyncio.create_subprocess_exec(
        tool,
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        if proc.returncode != 0:
            err_msg = stderr.decode("utf-8", errors="ignore")
            logger.error(f"DCMTK tool {tool} failed with exit code {proc.returncode}: {err_msg}")
            raise RuntimeError(f"DCMTK tool {tool} failed: {err_msg}")
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        logger.error(f"DCMTK tool {tool} timed out after {timeout} seconds")
        raise RuntimeError(f"DCMTK tool {tool} execution timed out")


def parse_keys_to_args(keys: Optional[List[str]]) -> List[str]:
    args = []
    if keys:
        for k in keys:
            if k and "=" in k:
                args.extend(["--key", k.strip()])
    return args


def refine_dicom_metadata(
    dcm_path: str,
    study_instance_uid: Optional[str] = None,
    series_instance_uid: Optional[str] = None,
    instance_number: Optional[int] = None,
):
    """Ensure SpecificCharacterSet ISO_IR 192 (UTF-8), apply batch UIDs if provided, tag webapps source, and clean DICOM metadata."""
    try:
        ds = pydicom.dcmread(dcm_path)
        ds.SpecificCharacterSet = "ISO_IR 192"
        ds.ImageComments = "SOURCE_WEBAPPS"
        ds.ConversionType = "WSD"
        ds.SecondaryCaptureDeviceManufacturer = "SIMRS-Khanza"
        ds.SecondaryCaptureDeviceManufacturerModelName = "dicom-converter-api"

        if study_instance_uid:
            ds.StudyInstanceUID = study_instance_uid
        if series_instance_uid:
            ds.SeriesInstanceUID = series_instance_uid
        if instance_number is not None:
            ds.InstanceNumber = str(instance_number)
        # Ensure SeriesNumber (0020,0011) is present for SATUSEHAT dicom-router ImagingStudy
        raw_sn = getattr(ds, "SeriesNumber", None)
        if raw_sn is None or str(raw_sn).strip() == "":
            ds.SeriesNumber = 1
        ds.save_as(dcm_path)
        logger.debug(f"Refined DICOM metadata for {dcm_path}")
    except Exception as e:
        logger.warning(f"Could not refine pydicom metadata for {dcm_path}: {e}")


def get_dcm_sop_instance_uid(dcm_path: str) -> str:
    """Extract SOPInstanceUID from a DICOM file."""
    try:
        ds = pydicom.dcmread(dcm_path, stop_before_pixels=True)
        return str(getattr(ds, "SOPInstanceUID", "")).strip()
    except Exception as e:
        logger.warning(f"Could not read SOPInstanceUID from {dcm_path}: {e}")
        return ""


def _png_to_unique_bmp(input_path: str, temp_dir: str) -> str:
    """Lossless PNG -> BMP conversion with a collision-free unique temp filename."""
    bmp_path = os.path.join(temp_dir, f"{uuid.uuid4().hex}_converted.bmp")
    with Image.open(input_path) as img:
        img.convert("RGB").save(bmp_path, "BMP")
    return bmp_path


async def convert_img(
    input_path: str,
    output_path: str,
    temp_dir: str,
    original_filename: str,
    keys: Optional[List[str]] = None,
    study_instance_uid: Optional[str] = None,
    series_instance_uid: Optional[str] = None,
    instance_number: Optional[int] = None,
) -> str:
    ext = os.path.splitext(original_filename)[1].lower()
    work_input = input_path
    temp_bmp = None
    cmd_args = []

    # Preserve lossless PNG pixels via unique-named intermediate BMP (safe for concurrent URLs)
    if ext == ".png":
        temp_bmp = await asyncio.to_thread(_png_to_unique_bmp, input_path, temp_dir)
        work_input = temp_bmp
        cmd_args.extend(["-i", "BMP"])
    elif ext == ".bmp":
        cmd_args.extend(["-i", "BMP"])

    cmd_args.extend(parse_keys_to_args(keys))
    cmd_args.extend([work_input, output_path])

    try:
        await run_dcmtk_tool("img2dcm", cmd_args)
    finally:
        if temp_bmp and os.path.exists(temp_bmp):
            try:
                os.remove(temp_bmp)
            except OSError:
                pass

    await asyncio.to_thread(
        refine_dicom_metadata,
        output_path,
        study_instance_uid,
        series_instance_uid,
        instance_number,
    )
    return output_path


async def convert_pdf(
    input_path: str,
    output_path: str,
    keys: Optional[List[str]] = None,
    study_instance_uid: Optional[str] = None,
    series_instance_uid: Optional[str] = None,
    instance_number: Optional[int] = None,
) -> str:
    cmd_args = parse_keys_to_args(keys)
    cmd_args.extend([input_path, output_path])
    await run_dcmtk_tool("pdf2dcm", cmd_args)
    await asyncio.to_thread(
        refine_dicom_metadata,
        output_path,
        study_instance_uid,
        series_instance_uid,
        instance_number,
    )
    return output_path


async def convert_cda(
    input_path: str,
    output_path: str,
    keys: Optional[List[str]] = None,
    study_instance_uid: Optional[str] = None,
    series_instance_uid: Optional[str] = None,
    instance_number: Optional[int] = None,
) -> str:
    cmd_args = parse_keys_to_args(keys)
    cmd_args.extend([input_path, output_path])
    await run_dcmtk_tool("cda2dcm", cmd_args)
    await asyncio.to_thread(
        refine_dicom_metadata,
        output_path,
        study_instance_uid,
        series_instance_uid,
        instance_number,
    )
    return output_path


async def convert_stl(
    input_path: str,
    output_path: str,
    keys: Optional[List[str]] = None,
    study_instance_uid: Optional[str] = None,
    series_instance_uid: Optional[str] = None,
    instance_number: Optional[int] = None,
) -> str:
    cmd_args = parse_keys_to_args(keys)
    cmd_args.extend([input_path, output_path])
    await run_dcmtk_tool("stl2dcm", cmd_args)
    await asyncio.to_thread(
        refine_dicom_metadata,
        output_path,
        study_instance_uid,
        series_instance_uid,
        instance_number,
    )
    return output_path
