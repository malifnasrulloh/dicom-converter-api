import os
import shutil
import tempfile
from typing import List, Optional
from urllib.parse import urlparse
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    orthanc_url: str = os.getenv("ORTHANC_URL", "")
    orthanc_port: str = os.getenv("ORTHANC_PORT", "8042")
    orthanc_user: str = os.getenv("ORTHANC_USER", "")
    orthanc_pass: str = os.getenv("ORTHANC_PASS", "")

    port: int = int(os.getenv("PORT", "8080"))
    host: str = os.getenv("HOST", "0.0.0.0")
    log_level: str = os.getenv("LOG_LEVEL", "INFO")
    data_dir: str = os.getenv("DATA_DIR", "/app/data")

    orthanc_dicom_port: int = int(os.getenv("ORTHANC_DICOM_PORT", "4242"))
    orthanc_aet: str = os.getenv("ORTHANC_AET", "ORTHANC")
    use_cstore_upload: bool = os.getenv("USE_CSTORE_UPLOAD", "false").lower() in ("true", "1", "yes")

    # Security & SSRF (configure hospital webapps hosts/IPs via ALLOWED_URL_HOSTS env var)
    allowed_url_hosts: str = os.getenv(
        "ALLOWED_URL_HOSTS",
        "127.0.0.1,localhost,host.docker.internal",
    )
    cors_origins: str = os.getenv("CORS_ORIGINS", "")
    converter_api_key: str = os.getenv("CONVERTER_API_KEY", "")

    # Bounded Concurrency (tuned for 4 vCPU / 8 GiB host)
    worker_count: int = int(os.getenv("WORKER_COUNT", "3"))
    dcmtk_concurrency: int = int(os.getenv("DCMTK_CONCURRENCY", "3"))
    url_download_concurrency: int = int(os.getenv("URL_DOWNLOAD_CONCURRENCY", "4"))
    cstore_concurrency: int = int(os.getenv("CSTORE_CONCURRENCY", "2"))
    max_batch_studies: int = int(os.getenv("MAX_BATCH_STUDIES", "50"))
    max_urls_per_study: int = int(os.getenv("MAX_URLS_PER_STUDY", "50"))

    # Disk Backpressure
    min_free_disk_pct: float = float(os.getenv("MIN_FREE_DISK_PCT", "5"))
    min_free_disk_gb: float = float(os.getenv("MIN_FREE_DISK_GB", "2"))

    max_image_upload_size: int = 50 * 1024 * 1024  # 50 MB
    max_pdf_upload_size: int = 100 * 1024 * 1024   # 100 MB
    max_cda_upload_size: int = 20 * 1024 * 1024    # 20 MB
    max_stl_upload_size: int = 100 * 1024 * 1024   # 100 MB

    job_ttl_hours: int = int(os.getenv("JOB_TTL_HOURS", "24"))

    @property
    def orthanc_base_url(self) -> str:
        if not self.orthanc_url:
            return ""
        url = self.orthanc_url.rstrip("/")
        if self.orthanc_port and not url.endswith(f":{self.orthanc_port}"):
            return f"{url}:{self.orthanc_port}"
        return url

    @property
    def is_orthanc_configured(self) -> bool:
        return bool(self.orthanc_url)

    def get_writable_data_dir(self) -> str:
        target = self.data_dir
        try:
            os.makedirs(target, exist_ok=True)
            test_file = os.path.join(target, ".write_test")
            with open(test_file, "w") as f:
                f.write("ok")
            os.remove(test_file)
            return target
        except OSError:
            fallback = os.path.join(tempfile.gettempdir(), "dicom_converter_data")
            os.makedirs(fallback, exist_ok=True)
            return fallback

    def get_allowed_hosts_list(self) -> List[str]:
        return [h.strip().lower() for h in self.allowed_url_hosts.split(",") if h.strip()]

    def get_cors_origins_list(self) -> List[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    def validate_url_allowed(self, url_str: str) -> Optional[str]:
        """Return None if allowed, otherwise an error reason string."""
        parsed = urlparse(url_str)
        if parsed.scheme not in ("http", "https"):
            return f"Disallowed URL scheme '{parsed.scheme}'"
        host = (parsed.hostname or "").lower()
        if not host:
            return "Missing URL hostname"
        allowed = self.get_allowed_hosts_list()
        if allowed and "*" not in allowed and host not in allowed:
            return f"Host '{host}' is not in ALLOWED_URL_HOSTS"
        return None

    def check_disk_space(self) -> dict:
        target = self.get_writable_data_dir()
        usage = shutil.disk_usage(target)
        free_gb = round(usage.free / (1024 ** 3), 2)
        free_pct = round((usage.free / usage.total) * 100.0, 1) if usage.total > 0 else 100.0
        critical = (free_pct < self.min_free_disk_pct) or (free_gb < self.min_free_disk_gb)
        warning = free_pct < 15.0
        return {
            "path": target,
            "free_gb": free_gb,
            "free_pct": free_pct,
            "warning": warning,
            "critical": critical,
        }

    def check_dcmtk_tools(self) -> dict[str, bool]:
        tools = ["img2dcm", "pdf2dcm", "cda2dcm", "stl2dcm"]
        return {tool: bool(shutil.which(tool)) for tool in tools}

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")


settings = Settings()
