from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field


class OrthancUploadResponse(BaseModel):
    ID: str
    ParentPatient: str
    ParentSeries: str
    ParentStudy: str
    Path: str
    Status: str


class OrthancModifyRequest(BaseModel):
    Replace: Optional[Dict[str, Any]] = None
    Remove: Optional[List[str]] = None
    Keep: Optional[List[str]] = None
    KeepSource: bool = False
    KeepLabels: bool = True
    Force: bool = True
    Synchronous: bool = True
    enqueue_preview: bool = True


class SendToOrthancFromURLsRequest(BaseModel):
    filetype: str
    urls: List[str]
    parameters: Optional[Dict[str, Any]] = None
    orthanc_modify: Optional[OrthancModifyRequest] = None


class FindStudyByAccessionRequest(BaseModel):
    accession_number: str = Field(..., alias="accession_number")


class FindPatientStudiesRequest(BaseModel):
    patient_id: str


class SendToModalityRequest(BaseModel):
    modality_ae: Optional[str] = None


class OrchestrateStudyItem(BaseModel):
    accession_number: str = ""
    filetype: str = "img"
    urls: List[str] = Field(default_factory=list)
    parameters: Optional[Dict[str, Any]] = None
    target_ae: Optional[str] = None


class OrchestrateUploadAndSendRequest(BaseModel):
    items: List[OrchestrateStudyItem]
    target_ae: Optional[str] = None


class OrchestrateBatchResponse(BaseModel):
    status: str
    batch_id: str
    job_ids: List[str]
    total: int
