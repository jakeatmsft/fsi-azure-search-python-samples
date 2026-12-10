"""Replayable, paged reconciliation steps shared by the Function and local runner."""

import copy
import csv
import io
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from azure.core.exceptions import (
    HttpResponseError,
    ServiceRequestError,
    ServiceResponseError,
)

from search_access import (
    TRANSIENT_STATUS,
    batches,
    classify,
    digest,
    record,
    schema_fingerprint,
    validate_pair,
)

CLASSIFICATIONS = ("missing_in_target", "extra_in_target", "outdated", "unchanged")
REPORTS = ("missing_in_target", "extra_in_target", "outdated", "all_changed")
COLUMNS = (
    "run_id",
    "document_id",
    "classification",
    "action",
    "reason",
    "primary_version",
    "dr_version",
    "primary_hash",
    "dr_hash",
    "source_payload_ref",
)
METRICS = ("succeeded", "failed", "retried", "retry_attempts")


def now():
    return datetime.now(timezone.utc).isoformat()


def zero_metrics():
    return {name: 0 for name in METRICS}


def add_metrics(left, right):
    return {name: left[name] + right[name] for name in METRICS}


def retry_delay(attempt, response=None):
    delay = min(2**attempt, 30)
    value = getattr(response, "headers", {}).get("Retry-After") if response else None
    if value:
        try:
            delay = max(delay, float(value))
        except ValueError:
            try:
                delay = max(
                    delay,
                    (
                        parsedate_to_datetime(value) - datetime.now(timezone.utc)
                    ).total_seconds(),
                )
            except (ValueError, TypeError):
                pass
    return delay


def initial_state(config, run_id):
    return {"config": config.to_dict(), "run_id": run_id, "stage": "begin", "step": 0}


class SnapshotChangedError(RuntimeError):
    pass


class SnapshotCursor:
    """Read at most one captured Search page into memory per cursor."""

    def __init__(self, store, prefix, label, position):
        self.store, self.prefix, self.label = store, prefix, label
        self.page, self.offset = position
        self.manifest = store.get(f"{prefix}/snapshots/{label}/manifest.json")
        if not self.manifest or not self.manifest["complete"]:
            raise RuntimeError("Cannot compare an incomplete snapshot")
        self.loaded_page, self.rows = None, []

    @property
    def position(self):
        return [self.page, self.offset]

    def peek(self):
        while self.page < self.manifest["pages"]:
            name = f"{self.prefix}/snapshots/{self.label}/{self.page:08d}.json"
            if self.loaded_page != self.page:
                self.rows = self.store.get(name)["records"]
                self.loaded_page = self.page
            if self.offset < len(self.rows):
                return {**self.rows[self.offset], "ref": f"{name}#{self.offset}"}
            self.page, self.offset = self.page + 1, 0
        return None

    def advance(self):
        self.offset += 1


class Synchronizer:
    def __init__(self, config, run_id, store, search):
        self.config, self.run_id, self.store, self.search = (
            config,
            run_id,
            store,
            search,
        )
        self.prefix = f"index-sync/{config.pair_id}/{run_id}"
        self.manifest = store.get(f"{self.prefix}/manifest.json")

    def own(self):
        self.store.check_owner(self.config.pair_id, self.run_id)

    def check_schemas(self):
        for side in ("primary", "dr"):
            if (
                schema_fingerprint(self.search.schema(side))
                != self.manifest["schema_hashes"][side]
            ):
                raise RuntimeError(f"{side} schema changed during the run")

    def step(self, original):
        """An activity may repeat this call with identical input after a host restart."""
        if (
            original["config"] != self.config.to_dict()
            or original["run_id"] != self.run_id
        ):
            raise ValueError("Checkpoint is bound to another run or configuration")
        checkpoint = f"{self.prefix}/steps/{original['step']:08d}.json"
        cached = self.store.get(checkpoint)
        if cached:
            if cached["input_hash"] != digest(original):
                raise ValueError("Checkpoint input changed")
            return cached["next"]
        state = copy.deepcopy(original)
        state.pop("wait_seconds", None)
        if state["stage"] != "begin":
            self.own()
            if (
                not self.manifest
                or self.manifest["config_hash"] != self.config.fingerprint
            ):
                raise ValueError(
                    "Run manifest is missing or belongs to another configuration"
                )
        try:
            self.dispatch(state)
        except Exception:
            if "summary" in state:
                state["summary"]["state"] = "failed"
                state["summary"]["failed_stage"] = original["stage"]
                self.store.put(f"{self.prefix}/summary.json", state["summary"])
            raise
        state["step"] += 1
        state["summary"]["updated_at"] = now()
        self.store.put(f"{self.prefix}/summary.json", state["summary"])
        self.store.put(
            checkpoint, {"input_hash": digest(original), "next": state}, immutable=True
        )
        return state

    def begin(self, state):
        self.store.ensure_container()
        self.store.acquire(self.config.pair_id, self.run_id)
        schemas = {side: self.search.schema(side) for side in ("primary", "dr")}
        key = validate_pair(
            schemas["primary"], schemas["dr"], self.config.version_field,
            single_page=self.config.single_page_scan,
        )
        if self.manifest:
            if self.manifest["config_hash"] != self.config.fingerprint:
                raise ValueError("Run configuration changed")
            self.check_schemas()
        else:
            self.manifest = {
                "run_id": self.run_id,
                "created_at": now(),
                "config_hash": self.config.fingerprint,
                "config": self.config.to_dict(),
                # Only field definitions are needed in snapshots. Do not persist
                # vectorizer credentials or other service-level schema settings.
                "key": key,
                "schemas": {k: {"fields": v["fields"]} for k, v in schemas.items()},
                "schema_hashes": {k: schema_fingerprint(v) for k, v in schemas.items()},
            }
            self.store.put(
                f"{self.prefix}/manifest.json", self.manifest, immutable=True
            )
        state.update(
            stage="scan_primary",
            scan=None,
            comparison=None,
            part=0,
            report_blocks={name: [] for name in REPORTS},
            completed_operations=zero_metrics(),
        )
        state["summary"] = {
            "run_id": self.run_id,
            "state": "scanning",
            "mode": self.config.mode,
            "created_at": self.manifest["created_at"],
            "pair_id": self.config.pair_id,
            "primary": {
                "endpoint": self.config.primary_endpoint,
                "index": self.config.primary_index,
            },
            "dr": {"endpoint": self.config.dr_endpoint, "index": self.config.dr_index},
            "comparison": {
                "version_field": self.config.version_field or None,
                "hash": "sha256",
            },
            "delete_extras": self.config.delete_extras,
            "consistency": "source_stable_declared"
            if self.config.source_stable
            else "best_effort",
            "snapshots": {},
            "counts": {name: 0 for name in CLASSIFICATIONS},
            "operations": zero_metrics(),
            "verification": {"status": "not_started"},
            "artifacts": {
                f"{name}.csv": f"{self.prefix}/{name}.csv" for name in REPORTS
            },
            "manifest": f"{self.prefix}/manifest.json",
        }

    def scan(self, state, label, side):
        fields = self.manifest["schemas"][side]["fields"]
        current = state.get("scan") or {
            "pages": 0,
            "count": 0,
            "after": None,
            "started_at": now(),
            "initial_count": self.search.count(side),
            "complete": False,
        }
        name = f"{self.prefix}/snapshots/{label}/{current['pages']:08d}.json"
        cached = self.store.get(name)
        if cached:
            next_scan = cached["next"]
        else:
            documents = self.search.page(
                side,
                self.manifest["key"],
                fields,
                current["after"],
                self.config.page_size,
            )
            if len(documents) > self.config.page_size:
                raise RuntimeError(
                    "Search returned more documents than the requested page"
                )
            rows, previous = [], current["after"]
            for document in documents:
                item = record(
                    document, fields, self.manifest["key"], self.config.version_field
                )
                if previous is not None and item["id"] <= previous:
                    raise RuntimeError("Non-increasing keys in a Search page")
                previous = item["id"]
                rows.append(item)
            next_scan = {
                **current,
                "after": previous,
                "count": current["count"] + len(rows),
            }
            if rows:
                next_scan["pages"] += 1
            else:
                if (
                    current["count"] != current["initial_count"]
                    or self.search.count(side) != current["initial_count"]
                ):
                    raise SnapshotChangedError(
                        f"{side} count changed or scan is incomplete"
                    )
                if (
                    schema_fingerprint(self.search.schema(side))
                    != self.manifest["schema_hashes"][side]
                ):
                    raise RuntimeError(f"{side} schema changed during scan")
                next_scan.update(complete=True, completed_at=now())
            self.store.put(name, {"records": rows, "next": next_scan}, immutable=True)
        state["scan"] = next_scan
        if next_scan["complete"]:
            self.store.put(
                f"{self.prefix}/snapshots/{label}/manifest.json",
                next_scan,
                immutable=True,
            )
            state["summary"]["snapshots"][label] = next_scan
            state["scan"] = None
            return True
        return False

    def compare(self, state, left_label, right_label, reports=False):
        comparison = state.get("comparison") or {
            "left": [0, 0],
            "right": [0, 0],
            "counts": {name: 0 for name in CLASSIFICATIONS},
            "mismatched_ids": [],
        }
        left = SnapshotCursor(self.store, self.prefix, left_label, comparison["left"])
        right = SnapshotCursor(
            self.store, self.prefix, right_label, comparison["right"]
        )
        rows = []
        for _ in range(self.config.compare_size):
            p, d = left.peek(), right.peek()
            if p is None and d is None:
                break
            if d is None or (p is not None and p["id"] < d["id"]):
                d = None
                left.advance()
            elif p is None or d["id"] < p["id"]:
                p = None
                right.advance()
            else:
                left.advance()
                right.advance()
            category, reason = classify(p, d)
            comparison["counts"][category] += 1
            if category == "unchanged":
                continue
            document_id = (p or d)["id"]
            if len(comparison["mismatched_ids"]) < 20:
                comparison["mismatched_ids"].append(document_id)
            rows.append(
                {
                    "run_id": self.run_id,
                    "document_id": document_id,
                    "classification": category,
                    "action": "upload"
                    if p
                    else "delete"
                    if self.config.delete_extras
                    else "report_only",
                    "reason": reason,
                    "primary_version": p["version"] if p else None,
                    "dr_version": d["version"] if d else None,
                    "primary_hash": p["hash"] if p else None,
                    "dr_hash": d["hash"] if d else None,
                    "source_payload_ref": p["ref"] if p else "",
                }
            )
        done = left.peek() is None and right.peek() is None
        comparison.update(left=left.position, right=right.position)
        state["comparison"] = comparison
        if reports:
            part = state["part"]
            self.store.put(f"{self.prefix}/work/{part:08d}.json", rows, immutable=True)
            for name in REPORTS:
                selected = (
                    rows
                    if name == "all_changed"
                    else [r for r in rows if r["classification"] == name]
                )
                if part == 0 or selected:
                    stream = io.StringIO(newline="")
                    writer = csv.DictWriter(stream, fieldnames=COLUMNS)
                    if part == 0:
                        writer.writeheader()
                    writer.writerows(selected)
                    self.store.stage_csv(
                        f"{self.prefix}/{name}.csv",
                        part,
                        stream.getvalue().encode("utf-8"),
                    )
                    state["report_blocks"][name].append(part)
            state["part"] += 1
            state["summary"]["counts"] = comparison["counts"].copy()
        return done

    def finalize_reports(self, state):
        counts = state["summary"]["counts"]
        counts["all_changed"] = sum(counts[k] for k in REPORTS if k != "all_changed")
        p = state["summary"]["snapshots"]["primary"]["count"]
        d = state["summary"]["snapshots"]["dr"]["count"]
        if (
            p != counts["missing_in_target"] + counts["outdated"] + counts["unchanged"]
            or d != counts["extra_in_target"] + counts["outdated"] + counts["unchanged"]
        ):
            raise RuntimeError("Classification totals do not match complete snapshots")
        for name in REPORTS:
            self.store.commit_csv(
                f"{self.prefix}/{name}.csv", state["report_blocks"][name]
            )
        self.store.put(
            f"{self.prefix}/worklist.json",
            {
                "config_hash": self.config.fingerprint,
                "parts": state["part"],
                "counts": counts,
                "schema_hashes": self.manifest["schema_hashes"],
                "complete": True,
            },
            immutable=True,
        )
        state["summary"]["planned"] = {
            "uploads": counts["missing_in_target"] + counts["outdated"],
            "deletes": counts["extra_in_target"] if self.config.delete_extras else 0,
            "retained_extras": 0
            if self.config.delete_extras
            else counts["extra_in_target"],
        }
        state.update(comparison=None, apply_part=0)
        if self.config.mode == "diff":
            state["stage"] = "done"
            state["summary"].update(state="completed_diff", completed_at=now())
            state["summary"]["verification"] = {"status": "not_requested"}
        else:
            state["stage"] = "upload"
            state["summary"]["state"] = "applying"

    def payload(self, row):
        name, offset = row["source_payload_ref"].rsplit("#", 1)
        if not name.startswith(f"{self.prefix}/snapshots/primary/"):
            raise ValueError("Worklist payload must belong to this primary snapshot")
        value = self.store.get(name)["records"][int(offset)]
        actual = record(
            value["document"],
            self.manifest["schemas"]["primary"]["fields"],
            self.manifest["key"],
            self.config.version_field,
        )
        if (
            actual["id"] != row["document_id"]
            or actual["hash"] != row["primary_hash"]
            or actual["version"] != row["primary_version"]
        ):
            raise ValueError("Captured primary payload no longer matches the worklist")
        return actual["document"]

    def apply(self, state, action):
        self.check_schemas()
        worklist = self.store.get(f"{self.prefix}/worklist.json")
        if (
            not worklist
            or not worklist["complete"]
            or worklist["config_hash"] != self.config.fingerprint
        ):
            raise ValueError("Cannot apply an incomplete or incompatible worklist")
        rows = [
            r
            for r in self.store.get(
                f"{self.prefix}/work/{state['apply_part']:08d}.json"
            )
            if r["action"] == action
        ]
        journal_name = f"{self.prefix}/results/{action}/{state['apply_part']:08d}.json"
        journal = self.store.get(journal_name) or {
            r["document_id"]: {"succeeded": False, "attempts": 0, "permanent": False}
            for r in rows
        }
        delay = 0
        try:
            pending_rows = [
                r for r in rows if not journal[r["document_id"]]["succeeded"]
            ]
            if any(
                journal[r["document_id"]]["permanent"]
                or journal[r["document_id"]]["attempts"] >= self.config.max_attempts
                for r in pending_rows
            ):
                raise RuntimeError(
                    "Indexing has permanent failures or exhausted retry limits; see results journal"
                )
            documents = (
                self.payload(r)
                if action == "upload"
                else {self.manifest["key"]: r["document_id"]}
                for r in pending_rows
            )
            for batch in batches(documents, action, self.config.batch_size):
                self.own()
                keys = [doc[self.manifest["key"]] for doc in batch]
                for key in keys:
                    journal[key]["attempts"] += 1
                # Record attempted delivery before issuing writes. An ambiguous crash is replayed.
                self.store.put(journal_name, journal)
                try:
                    results = self.search.write(action, batch)
                except (
                    HttpResponseError,
                    ServiceRequestError,
                    ServiceResponseError,
                ) as error:
                    status = getattr(error, "status_code", None)
                    permanent = status is not None and status not in TRANSIENT_STATUS
                    for key in keys:
                        journal[key].update(status_code=status, permanent=permanent)
                    delay = max(
                        delay,
                        retry_delay(
                            max(journal[k]["attempts"] for k in keys),
                            getattr(error, "response", None),
                        ),
                    )
                else:
                    by_key = {item.key: item for item in results}
                    if len(by_key) != len(results) or set(by_key) != set(keys):
                        raise RuntimeError(
                            "Search did not return one indexing result per requested key"
                        )
                    for key in keys:
                        result = by_key[key]
                        journal[key].update(
                            succeeded=result.succeeded,
                            status_code=result.status_code,
                            permanent=not result.succeeded
                            and result.status_code not in TRANSIENT_STATUS,
                        )
                        if not result.succeeded:
                            delay = max(delay, retry_delay(journal[key]["attempts"]))
                self.store.put(journal_name, journal)
            remaining = [value for value in journal.values() if not value["succeeded"]]
            if any(
                v["permanent"] or v["attempts"] >= self.config.max_attempts
                for v in remaining
            ):
                raise RuntimeError("Indexing failed; see per-document results journal")
        finally:
            metrics = {
                "succeeded": sum(v["succeeded"] for v in journal.values()),
                "failed": sum(
                    not v["succeeded"] and v["attempts"] > 0 for v in journal.values()
                ),
                "retried": sum(v["attempts"] > 1 for v in journal.values()),
                "retry_attempts": sum(
                    max(0, v["attempts"] - 1) for v in journal.values()
                ),
            }
            state["summary"]["operations"] = add_metrics(
                state["completed_operations"], metrics
            )
        if remaining:
            state["wait_seconds"] = delay
            return
        state["completed_operations"] = state["summary"]["operations"].copy()
        state["apply_part"] += 1
        if state["apply_part"] == state["part"]:
            state.update(
                apply_part=0, stage="delete" if action == "upload" else "verify_primary"
            )
            if state["stage"] == "delete" and not self.config.delete_extras:
                state["stage"] = "verify_primary"

    def retry_verification(self, state):
        if state["verify_attempt"] + 1 >= self.config.verify_attempts:
            raise RuntimeError(
                "DR verification did not converge within the configured attempts"
            )
        state.update(
            verify_attempt=state["verify_attempt"] + 1,
            stage="verify_dr",
            scan=None,
            comparison=None,
            wait_seconds=self.config.verify_delay_seconds,
        )

    def dispatch(self, state):
        stage = state["stage"]
        if stage == "begin":
            self.begin(state)
        elif stage in ("scan_primary", "scan_dr"):
            side = "primary" if stage == "scan_primary" else "dr"
            if self.scan(state, side, side):
                state["stage"] = "scan_dr" if side == "primary" else "compare"
        elif stage == "compare":
            state["summary"]["state"] = "comparing"
            if self.compare(state, "primary", "dr", reports=True):
                state["stage"] = "finalize_reports"
        elif stage == "finalize_reports":
            self.finalize_reports(state)
        elif stage in ("upload", "delete"):
            self.apply(state, stage)
        elif stage == "verify_primary":
            state["summary"]["state"] = "verifying"
            if self.scan(state, "verify-primary", "primary"):
                state["stage"] = "compare_primary"
        elif stage == "compare_primary":
            if self.compare(state, "primary", "verify-primary"):
                counts = state["comparison"]["counts"]
                if any(counts[name] for name in REPORTS if name != "all_changed"):
                    state["summary"]["verification"] = {
                        "status": "primary_changed",
                        **state["comparison"],
                    }
                    raise RuntimeError(
                        "Primary changed since capture; start a new reconciliation"
                    )
                state.update(stage="verify_dr", comparison=None, verify_attempt=0)
        elif stage == "verify_dr":
            try:
                if self.scan(state, f"verify-dr-{state['verify_attempt']}", "dr"):
                    state["stage"] = "compare_dr"
            except SnapshotChangedError:
                self.retry_verification(state)
        elif stage == "compare_dr":
            if self.compare(state, "primary", f"verify-dr-{state['verify_attempt']}"):
                result = state["comparison"]
                counts = result["counts"]
                success = not (
                    counts["missing_in_target"]
                    or counts["outdated"]
                    or (self.config.delete_extras and counts["extra_in_target"])
                )
                state["summary"]["verification"] = {
                    "status": "passed" if success else "pending",
                    "attempt": state["verify_attempt"] + 1,
                    "counts": counts,
                    "difference_ids_sample": result["mismatched_ids"],
                    "retained_extras": counts["extra_in_target"],
                }
                if success:
                    self.check_schemas()
                    state["stage"] = "done"
                    state["summary"].update(state="completed_sync", completed_at=now())
                else:
                    self.retry_verification(state)
        else:
            raise ValueError(f"Unknown synchronization stage: {stage}")
