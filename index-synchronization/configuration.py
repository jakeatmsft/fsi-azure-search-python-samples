"""Non-secret configuration captured once for each synchronization run."""

import hashlib
import json
import os
import re
from dataclasses import asdict, dataclass
from urllib.parse import urlsplit


def endpoint(value):
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in ("", "/")
        or parsed.port
    ):
        raise ValueError("Service endpoints must be HTTPS origins without credentials")
    return f"https://{parsed.hostname.lower()}"


def boolean(value):
    if value.lower() not in ("true", "false"):
        raise ValueError(f"Expected true or false, got {value!r}")
    return value.lower() == "true"


@dataclass(frozen=True)
class Config:
    primary_endpoint: str
    primary_index: str
    dr_endpoint: str
    dr_index: str
    storage_url: str
    container: str = "index-synchronization"
    version_field: str = ""
    mode: str = "sync"
    delete_extras: bool = False
    source_stable: bool = False
    page_size: int = 200
    batch_size: int = 100
    compare_size: int = 200
    max_attempts: int = 5
    verify_attempts: int = 6
    verify_delay_seconds: int = 10
    single_page_scan: bool = False

    def __post_init__(self):
        for name in ("primary_endpoint", "dr_endpoint", "storage_url"):
            object.__setattr__(self, name, endpoint(getattr(self, name)))
        for name in (self.primary_index, self.dr_index):
            if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,127}", name):
                raise ValueError("Invalid Search index name")
        if (self.primary_endpoint, self.primary_index) == (
            self.dr_endpoint,
            self.dr_index,
        ):
            raise ValueError("Primary and DR must be different indexes")
        if (
            not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{1,61})[a-z0-9]", self.container)
            or "--" in self.container
        ):
            raise ValueError("Invalid report container name")
        if self.mode not in ("diff", "sync"):
            raise ValueError("SYNC_MODE must be diff or sync")
        for name in ("page_size", "batch_size", "compare_size"):
            if not 1 <= getattr(self, name) <= 1000:
                raise ValueError(f"{name} must be between 1 and 1000")
        if not 1 <= self.max_attempts <= 10 or not 1 <= self.verify_attempts <= 30:
            raise ValueError("Invalid retry or verification attempt limit")
        if not 1 <= self.verify_delay_seconds <= 60:
            raise ValueError("Verification delay must be between 1 and 60 seconds")
        if self.single_page_scan and self.page_size != 1000:
            raise ValueError("SINGLE_PAGE_SCAN requires SCAN_PAGE_SIZE=1000")

    @classmethod
    def from_env(cls):
        return cls(
            primary_endpoint=os.environ["PRIMARY_SEARCH_ENDPOINT"],
            primary_index=os.environ["PRIMARY_INDEX_NAME"],
            dr_endpoint=os.environ["DR_SEARCH_ENDPOINT"],
            dr_index=os.environ["DR_INDEX_NAME"],
            storage_url=os.environ["REPORT_STORAGE_ACCOUNT_URL"],
            container=os.getenv("REPORT_CONTAINER", "index-synchronization"),
            version_field=os.getenv("VERSION_FIELD", ""),
            mode=os.getenv("SYNC_MODE", "sync"),
            delete_extras=boolean(os.getenv("DELETE_EXTRAS", "false")),
            source_stable=boolean(os.getenv("SOURCE_STABLE", "false")),
            page_size=int(os.getenv("SCAN_PAGE_SIZE", "200")),
            batch_size=int(os.getenv("WRITE_BATCH_SIZE", "100")),
            compare_size=int(os.getenv("COMPARE_PAGE_SIZE", "200")),
            max_attempts=int(os.getenv("MAX_WRITE_ATTEMPTS", "5")),
            verify_attempts=int(os.getenv("VERIFY_ATTEMPTS", "6")),
            verify_delay_seconds=int(os.getenv("VERIFY_DELAY_SECONDS", "10")),
            single_page_scan=boolean(os.getenv("SINGLE_PAGE_SCAN", "false")),
        )

    def to_dict(self):
        return asdict(self)

    @property
    def pair_id(self):
        values = [
            self.primary_endpoint,
            self.primary_index,
            self.dr_endpoint,
            self.dr_index,
        ]
        return hashlib.sha256(json.dumps(values).encode()).hexdigest()[:24]

    @property
    def fingerprint(self):
        return hashlib.sha256(
            json.dumps(self.to_dict(), sort_keys=True).encode()
        ).hexdigest()
