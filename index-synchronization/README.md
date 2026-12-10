---
page_type: sample
languages:
  - python
name: "Synchronize a primary Azure AI Search index to DR using Azure Functions"
description: |
  Periodically compare primary and DR search indexes, write CSV difference reports,
  and synchronize documents through Search APIs without a DR indexer.
products:
  - azure
  - azure-cognitive-search
  - azure-functions
urlFragment: python-index-synchronization
---

# Periodic index synchronization with Azure Functions

This sample uses a timer-triggered Python Azure Function to synchronize **one primary Azure AI Search index to one DR index**. Every 30 minutes by default, it captures both indexes, compares IDs, versions, and content hashes, writes difference reports, and updates DR using Search document APIs. It creates no DR indexer, data source, or skillset.

Primary is authoritative. Missing and outdated DR documents are replaced with complete primary documents, including existing stored vectors. Extra DR documents are reported by default; set `DELETE_EXTRAS=true` to delete them after all uploads succeed.

See the [backup, restore, and synchronization guide](index_migration_steps.md) for the complete procedure and required field settings.

## What each run produces

Artifacts are stored in your report container at `index-sync/<pair-id>/<run-id>/`.

| File | Contents |
|---|---|
| `missing_in_target.csv` | Primary documents absent from DR, with an `upload` action. |
| `extra_in_target.csv` | DR documents absent from primary, with a `report_only` or `delete` action. |
| `outdated.csv` | Matching IDs with different versions or content hashes, with an `upload` action. |
| `all_changed.csv` | The combined synchronization worklist, one row per changed ID. |
| `summary.json` | Snapshot counts, classification counts, planned operations, outcomes, and verification status. |

All four CSV files use these columns:

```text
run_id,document_id,classification,action,reason,primary_version,dr_version,primary_hash,dr_hash,source_payload_ref
```

Empty reports still contain a header. `source_payload_ref` points to a captured primary document in the same run's snapshot blobs. The Function applies those captured payloads, so the reports describe the documents actually sent to DR. Internal manifests, paged snapshots, worklists, activity checkpoints, and per-document result journals are also retained in that prefix.

The sample always computes a SHA-256 hash over schema-normalized document content. If `VERSION_FIELD` is set, that field is compared separately and excluded from the content hash. A content change with an unchanged version is still detected. A DR version higher than primary is also classified as outdated, because primary remains authoritative.

## Files

| File | Purpose |
|---|---|
| `function_app.py` | Periodic timer, Durable orchestrator, and activity bindings. |
| `synchronization.py` | Paged scans, streaming comparison, reports, application, and verification. |
| `search_access.py` | Search SDK adapter, schema validation, normalization, and batch limits. |
| `artifacts.py` | Blob snapshots, reports, checkpoints, and exclusive run ownership. |
| `configuration.py` | Validated settings captured once per run. |
| `local.settings.json.sample` | Local Function configuration template. |
| `terraform/` | Azure resources, managed identity permissions, configuration, and ZIP deployment of the Function code. |

## Prerequisites

- Python 3.10 or later, Azure CLI, and Azure Functions Core Tools v4 for running the timer locally or publishing.
- Two existing Azure AI Search indexes with compatible fields, types, keys, and vector dimensions. Each key must be a retrievable, filterable, sortable string.
- Every mirrored field must be retrievable. Vector fields must also have `stored=true`. Configure any query-time vectorizers and external dependencies separately on DR.
- Azure Blob Storage for reports and snapshots. Use a private container; snapshots contain full document content.
- An Azure Function App with a Python runtime and Durable Functions support. For local timer execution, run Azurite for the host's development storage or configure an Azure host storage account.

Use `DefaultAzureCredential` for Search and report storage. Sign in with `az login` locally. The Terraform deployment creates a user-assigned managed identity, selects it with `AZURE_CLIENT_ID`, and assigns the required roles. For an independently provisioned Function App, configure its managed identity with these permissions:

| Resource | Required roles |
|---|---|
| Primary Search service | Search Index Data Reader, plus Search Service Contributor for index-definition reads. A custom read-only schema role can replace the latter. |
| DR Search service | Search Index Data Contributor, plus index-definition read permission as above. |
| Report storage account | Storage Blob Data Contributor. The account scope permits the sample to create its report container. |
| Function host storage | Roles required by identity-based Functions and Durable storage; see the deployment notes below. |

The recurring Function reads primary documents and updates DR documents. Provision both index schemas before running it.

## Configure and run locally

### Legacy small-index exception

The normal scan requires the document ID to be **filterable and sortable**, and
**all fields must be retrievable** (vectors must also be stored). Setting
`SINGLE_PAGE_SCAN=true` with `SCAN_PAGE_SIZE=1000` permits an unsortable ID only
when each index contains at most 1,000 documents. Each scan reads the complete
small index and sorts by ID locally. Counts, duplicate IDs, schema consistency,
and the existing post-write verification still apply. The job fails if the limit
is exceeded or the response is incomplete; rebuild with a filterable, sortable
ID before growing beyond this bound. There is no exception for hidden fields.

Terraform exposes this as `sync.single_page_scan=true` and
`sync.scan_page_size=1000`. The [migration guide](index_migration_steps.md)
explains the separate backup/restore prerequisites; this synchronization option
does not relax the migration script's key requirements.

Run these commands from this folder:

```bash
python -m venv .venv
source .venv/bin/activate
# Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
cp local.settings.json.sample local.settings.json
az login
```

Edit `local.settings.json` with your Search endpoints, index names, and report storage account URL. Set `VERSION_FIELD` to your version field, or leave it empty to compare content hashes only. Local settings are ignored by Git and excluded from Function deployment.

The supplied settings run in `sync` mode and retain extra DR documents. To generate reports without applying changes, use `SYNC_MODE=diff`. Set `DELETE_EXTRAS=true` to also delete target-only documents.

To run the recurring Function locally, start Azurite when using the template's `AzureWebJobsStorage=UseDevelopmentStorage=true`, then run:

```bash
func start
```

The timer waits for the next scheduled occurrence; it does not run immediately on host startup. For a quick local timer demonstration, temporarily use `SYNC_SCHEDULE=0 */1 * * * *`.

## Schedule and application settings

`SYNC_SCHEDULE` uses the Functions six-field NCRONTAB format: **second, minute, hour, day, month, day-of-week**. The examples below use UTC with the default host timezone.

| Schedule | Setting |
|---|---|
| Every 30 minutes, the supplied default | `0 */30 * * * *` |
| Every 5 minutes | `0 */5 * * * *` |
| Every hour | `0 0 * * * *` |
| Daily at 02:00 UTC | `0 0 2 * * *` |

| Setting | Default / meaning |
|---|---|
| `PRIMARY_SEARCH_ENDPOINT`, `PRIMARY_INDEX_NAME` | Required primary location. |
| `DR_SEARCH_ENDPOINT`, `DR_INDEX_NAME` | Required DR location. |
| `REPORT_STORAGE_ACCOUNT_URL` | Required Azure Blob service URL. |
| `REPORT_CONTAINER` | `index-synchronization`. |
| `SYNC_MODE` | `sync`; use `diff` for reports only. |
| `DELETE_EXTRAS` | `false`; `true` also removes target-only documents. An empty primary then produces an empty DR index. |
| `VERSION_FIELD` | Empty by default; set to your version field to compare it alongside content hashes. |
| `SOURCE_STABLE` | `false`; set `true` only when primary ingestion is externally paused through verification. This records the consistency assumption and does not pause ingestion. |
| `SINGLE_PAGE_SCAN` | `false`; `true` permits unsortable keys only for complete indexes of at most 1,000 documents, with `SCAN_PAGE_SIZE=1000`. |
| `SCAN_PAGE_SIZE`, `COMPARE_PAGE_SIZE` | `200` documents per page or comparison step. |
| `WRITE_BATCH_SIZE` | `100` actions, additionally bounded by a 15 MiB serialized request budget. |
| `MAX_WRITE_ATTEMPTS` | `5` delivery attempts per document, including attempts with ambiguous delivery. |
| `VERIFY_ATTEMPTS`, `VERIFY_DELAY_SECONDS` | `6` DR verification scans, separated by 10 seconds after a mismatch. |

All applications sharing a primary/DR pair must use the same report storage account and container for the run lock to coordinate them. A scheduled occurrence is skipped while that pair is busy. A race between starters is resolved by the lease acquired before scanning.

## Deploy the recurring Function

The [Terraform configuration](terraform/main.tf) provisions a resource group, a Linux Python 3.12 Function App, a dedicated App Service plan, storage, a managed identity, Search and storage role assignments, and Application Insights with a Log Analytics workspace. It also packages and publishes the Python code, installing dependencies through an Azure remote build.

The default plan is **B1 with Always On**, so the timer runs even when the app receives no HTTP requests. This plan incurs charges while idle; choose `service_plan_sku` and `location` for your deployment. Host state and reports use one dedicated storage account. The Function creates its private report container on its first run.

Deployment prerequisites:

- Terraform 1.9 or later and Azure CLI authentication, or an AzureRM-supported service principal/workload identity.
- Permission to create resources and role assignments in the hosting subscription, plus role-assignment permission on both existing Search services. Services in other subscriptions must be in the same Entra tenant.
- Existing compatible indexes with Search role-based authentication enabled. This configuration targets Azure public cloud and uses public service endpoints. Search firewalls must allow the Function's outbound traffic; `function_outbound_ip_addresses` lists the possible outbound addresses. Private endpoint deployments need their own network integration and DNS configuration.

For a new deployment, run from this folder, copy the variable template, and fill in your subscription, existing Search service resource IDs, index names, and desired region. Set `schedule_enabled=false` until restore and deployment checks pass. Set `private_storage=true` and/or `deploy_with_terraform=false` before the first plan when your environment requires the options described below. For an existing deployment, retain its state and edit its existing variable file.

```bash
az login
cp terraform/terraform.tfvars.example terraform/terraform.tfvars
# Edit terraform/terraform.tfvars before continuing.
terraform -chdir=terraform init
terraform -chdir=terraform plan -out=deployment.tfplan
terraform -chdir=terraform apply deployment.tfplan
```

The full [variable list](terraform/variables.tf) includes the schedule, run mode, deletion policy, version field, page sizes, and retry settings. For example:

```hcl
schedule_enabled = false # Enable after restore and deployment verification.

sync = {
  schedule      = "0 */30 * * * *"
  mode          = "sync"
  delete_extras = false
  version_field = ""
}
```

For environments that disable public Storage access and SCM password publishing,
set `private_storage=true` and `deploy_with_terraform=false`. The optional
`private-storage.tf` creates an isolated VNet, Function integration subnet, and
Blob/Queue/Table private endpoints with private DNS. AzureRM uses ARM operations
for storage management in this mode (`features.storage.data_plane_available=false`),
so the deploying workstation does not need storage network access. Choose a
nonoverlapping VNet address range before connecting this network to other networks.

Publish the generated ZIP with a current Azure CLI, which supports Entra
authentication when SCM basic authentication is disabled:

```powershell
$package = terraform -chdir=terraform output -raw function_package_file
az functionapp deployment source config-zip --resource-group <hosting-rg> --name <function-app> --src $package --build-remote true
```

When using this option, republish after runtime code or requirements change;
Terraform manages infrastructure but no longer performs the ZIP upload. Private
report containers are accessible only through the VNet or a connected network.
The optional private endpoints and DNS also incur charges.

The timer starts at the next scheduled UTC occurrence after deployment. Set `schedule_enabled=false` and apply to pause new scheduled runs; existing orchestrations continue. Set `sync.mode="diff"` for periodic reporting without DR writes.

Terraform creates the user-assigned identity and its role assignments before publishing the app. The Function uses this identity for Search and for host/report storage; no Search keys or storage connection strings are placed in its settings. Storage permissions include blob, queue, table, and storage account access required by the host and Durable backend. Azure role changes can take time to propagate; if the first deployment reports authorization failures, allow propagation and rerun the deployment.

The AzureRM provider uses Entra authentication for storage data operations (`storage_use_azuread=true`), and the account disables shared-key access. When storage data-plane operations are enabled, the deploying identity also needs the relevant blob data permissions; private-storage mode uses ARM management instead. With `deploy_with_terraform=true`, ZIP deployment uses SCM publishing credentials and enables WebDeploy publishing authentication. With `deploy_with_terraform=false`, SCM password publishing is disabled and the ZIP is published separately. FTP publishing is disabled in both modes. Keep Terraform state private because provider state can include credentials. The provider lock file is included for reproducible dependency selection; local variable files, state, plans, provider caches, and generated ZIPs are ignored by Git.

After deployment, inspect the outputs with `terraform -chdir=terraform output`. Verify that `scheduled_sync`, `synchronize`, `sync_step`, and `close_run` are registered before enabling the timer, then check Function logs and `summary.json` after a scheduled occurrence. Re-run plan/apply after editing Python files or `requirements.txt`: the package filename includes a source hash. Terraform publishes the changed code only when `deploy_with_terraform=true`; otherwise republish separately. Azure builds the Python dependencies remotely; the generated ZIP contains only the runtime files, `host.json`, and `requirements.txt`.

The supplied `host.json` permits ten-minute activities, while orchestration continues across many bounded activities. Reduce page sizes for very large documents or slower services. The generated `.build/` ZIP must remain available between a saved plan and its apply; when using separate CI jobs, transfer that package with the plan.

## Consistency, verification, and recovery

Search queries do not provide a transactional snapshot or a document change feed. The default periodic mode is **best-effort reconciliation** while primary ingestion may be active. A count change during capture aborts that run. Before reporting successful synchronization, the Function rescans primary to detect changes since capture and checks DR against the original primary snapshot. Continuous writes can therefore cause a run to fail and require a later scheduled run.

For a stable mirror, pause primary ingestion, wait for previous writes to become visible, keep primary stable through verification, and ensure this Function is DR's only writer. `SOURCE_STABLE=true` records that externally maintained condition. Scans and unchanged counts cannot prove transactional consistency on their own.

Each batch checks individual Search results. Transient document and request failures are retried with Durable timers; HTTP `Retry-After` is honored when available. The Search client's automatic request retries are disabled so delivery attempts are tracked by the journal. Full uploads and key-based deletes can be replayed after an ambiguous response. `retried` counts documents with multiple delivery attempts; `retry_attempts` counts the additional attempts. A partial run may already have changed DR even if the run ultimately fails. No deletes begin until every planned upload succeeds.

Verification checks IDs, content hashes, and configured versions. With deletion disabled, a successful run can retain extras, which remain explicitly counted in the summary. A successful run is `completed_sync`; a reports-only run is `completed_diff`. Failed runs include their failed stage when available, and document write results remain under `results/`.

Durable checkpoints resume interrupted host execution using the same run settings and snapshots. A blob lease holds exclusive ownership across scheduling delays and restarts. It has no automatic expiration, is checked before writes, and is released on normal completion or handled failure. If an orchestration is externally terminated or cleanup cannot run, scheduled runs remain skipped. Confirm that the owning orchestration is terminal and no activity is executing before breaking the lease on `locks/<pair-id>.lock` with Azure Storage tooling. The blob body identifies the owning run. Start a fresh reconciliation after recovery; do not manually apply an old worklist against changed primary data.

## Clean up

Stop or disable `scheduled_sync` before removing the Function App and its dedicated host storage. Remove completed run prefixes from the report container when no longer needed. Reports and document snapshots are retained until you remove them or configure a storage lifecycle policy.

For a Terraform deployment, set `schedule_enabled=false`, apply, and let active runs finish. Copy any reports you want to keep before running `terraform -chdir=terraform destroy`; destruction removes the deployment's storage and monitoring resources as well as the Function. Existing Search services and indexes are outside this Terraform configuration.
