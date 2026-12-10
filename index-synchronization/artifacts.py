"""Blob-backed reports, immutable checkpoints, and exclusive run ownership."""

import base64
import json

from azure.core.exceptions import (
    HttpResponseError,
    ResourceExistsError,
    ResourceNotFoundError,
)
from azure.storage.blob import (
    BlobBlock,
    BlobLeaseClient,
    BlobServiceClient,
    ContentSettings,
)

from search_access import encoded


class RunBusyError(RuntimeError):
    pass


def block_id(number):
    return base64.b64encode(f"{number:08d}".encode()).decode()


class BlobArtifacts:
    def __init__(self, config, credential):
        self.service = BlobServiceClient(
            config.storage_url,
            credential=credential,
            connection_timeout=10,
            read_timeout=30,
            retry_total=3,
        )
        self.container = self.service.get_container_client(config.container)

    def ensure_container(self):
        try:
            self.container.create_container()
        except ResourceExistsError:
            pass

    def get(self, name):
        try:
            return json.loads(
                self.container.get_blob_client(name).download_blob().readall()
            )
        except ResourceNotFoundError:
            return None

    def put(self, name, value, immutable=False):
        data = encoded(value)
        try:
            self.container.get_blob_client(name).upload_blob(
                data,
                overwrite=not immutable,
                content_settings=ContentSettings(content_type="application/json"),
            )
        except ResourceExistsError:
            if self.get(name) != value:
                raise RuntimeError(f"Immutable artifact differs on replay: {name}")

    def stage_csv(self, name, number, data):
        self.container.get_blob_client(name).stage_block(block_id(number), data)

    def commit_csv(self, name, numbers):
        if len(numbers) > 50000:
            raise ValueError(
                "Report exceeds Blob Storage's block limit; use larger comparison pages"
            )
        self.container.get_blob_client(name).commit_block_list(
            [BlobBlock(block_id(n)) for n in numbers],
            content_settings=ContentSettings(content_type="text/csv; charset=utf-8"),
        )

    def acquire(self, pair_id, run_id):
        blob = self.container.get_blob_client(f"locks/{pair_id}.lock")
        try:
            blob.upload_blob(b"", overwrite=False)
        except HttpResponseError as error:
            # An existing leased blob can report LeaseIdMissing (412), rather
            # than BlobAlreadyExists (409), for the conditional create.
            if error.status_code not in (409, 412):
                raise
        lease = BlobLeaseClient(blob, lease_id=run_id)
        try:
            lease.renew()  # An activity replay can already own this lease.
        except HttpResponseError as error:
            if error.status_code not in (409, 412):
                raise
            try:
                # Infinite duration survives Durable scheduling gaps and host restarts.
                lease.acquire(lease_duration=-1)
            except HttpResponseError as busy:
                if busy.status_code not in (409, 412):
                    raise
                raise RunBusyError("Another run owns this index pair") from busy
        blob.upload_blob(encoded({"run_id": run_id}), overwrite=True, lease=lease)

    def check_owner(self, pair_id, run_id):
        blob = self.container.get_blob_client(f"locks/{pair_id}.lock")
        BlobLeaseClient(blob, lease_id=run_id).renew()

    def is_locked(self, pair_id):
        try:
            properties = self.container.get_blob_client(
                f"locks/{pair_id}.lock"
            ).get_blob_properties()
            return properties.lease.status == "locked"
        except ResourceNotFoundError:
            return False

    def release(self, pair_id, run_id):
        blob = self.container.get_blob_client(f"locks/{pair_id}.lock")
        try:
            BlobLeaseClient(blob, lease_id=run_id).release()
        except HttpResponseError as error:
            if error.status_code not in (404, 409, 412):
                raise

    def close(self):
        self.service.close()
