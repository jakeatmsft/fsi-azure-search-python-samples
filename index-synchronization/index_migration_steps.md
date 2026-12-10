# Azure AI Search backup, restore, and synchronization guide

This guide describes how to back up an Azure AI Search index, restore it to a new index, verify the restored data, and optionally configure recurring synchronization to a recovery service.

It uses the existing [migration script](../embedding-model-migration/python/migrate.py) and [synchronization sample](README.md). All shell commands below run from the **repository root**, not from the `index-synchronization` folder.

Replace the `<placeholders>` with your environment’s values. Skip optional steps that do not apply. Stop if a command fails; resolve the error before continuing.

## Environment

- Subscription: `<subscription ID>`
- Source Search service: `<source service name>`
- Source resource group: `<source resource group>`
- Source endpoint: `https://<source service name>.search.windows.net`
- Source index: `<source index name>`
- Recovery Search service: `<recovery service name>`
- Recovery resource group: `<recovery resource group>`
- Recovery endpoint: `https://<recovery service name>.search.windows.net`
- Recovery index: `<new recovery index name>`
- Backup directory: `<private backup directory>`
- Optional synchronization Function: `<Function App name>`
- Optional synchronization schedule: `<schedule in UTC>`

## Important limitations and requirements

- The backup contains the index schema and retrievable document values. It does not back up or provision Search services, indexers, data sources, skillsets, aliases, external models, networking, or other service settings.
- **Every document field must have `retrievable=true`, including nested fields. Vector fields must also have `stored=true`.** Hidden or unstored values cannot be recovered through a Search document export.
- **The document ID/key must be an `Edm.String` field with `key=true`, `retrievable=true`, `filterable=true`, and `sortable=true`.** The current backup script requires these settings regardless of document count.
- Backups contain document content. Store them in a private location outside source control and restrict access appropriately.
- Freeze source writes and schema changes during backup. The `--source-frozen` flag is an operator assertion; the script does not pause ingestion.
- Restore only to a new index name. The restore script refuses to overwrite an existing index.
- A recurring synchronized copy is not a historical backup. Retain independent backups.

### Schema compatibility

Changing the filterable/sortable attributes of an existing key requires rebuilding the index. Prepare a separate compatible index and move ingestion as appropriate; do not delete a source index merely to satisfy this prerequisite. See the [migration README](../embedding-model-migration/python/README.md).

The current migration script uses Search API `2025-09-01`. Legacy vector schemas whose field-to-algorithm bindings are omitted by that API require a separately validated schema migration before using this procedure. Inspect vector profiles and field bindings as well as document counts. The current migration CLI does not expose a single-page backup mode or an API-version override.

## 1. Prepare tools and access

Run PowerShell 7.4+ from the repository root. Use Python **3.11 or later** and install the migration dependencies:

```powershell
Set-Location '<repository root>'
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true

az login
az account set --subscription '<subscription ID>'
python -m pip install -r .\embedding-model-migration\python\requirements.txt
```

Set the environment-specific values:

```powershell
$sourceEndpoint = 'https://<source service name>.search.windows.net'
$recoveryEndpoint = 'https://<recovery service name>.search.windows.net'
$sourceIndex = '<source index name>'
$recoveryIndex = '<new recovery index name>'
$backupDirectory = '<private backup directory>'
```

Both services must accept Microsoft Entra authentication. The operator needs the following roles, or equivalent permissions, at the relevant service scopes:

| Service | Required access |
|---|---|
| Source | Search Service Contributor for schema reads, and Search Index Data Reader for document reads. |
| Recovery | Search Service Contributor for schema creation/reads, and Search Index Data Contributor for document writes/reads. |

An Owner or Contributor management role alone does not grant Search document access. Have an administrator with role-assignment permission grant missing roles, and allow time for them to propagate.

All Search requests should use Microsoft Entra authentication. Do not put Search admin keys in scripts or command history.

## 2. Provision or select the recovery service

Use an existing recovery Search service or provision a separate service in a different region from the source for cross-region recovery. Confirm that it is healthy (`provisioningState=Succeeded`, `status=running`), permits access from the operator and synchronization host, and has sufficient capacity for the index and expected workload.

Recovery capacity, networking, authentication, redundancy, and cost should meet your organization’s recovery requirements. A small test configuration is not necessarily suitable for production.

Grant the operator permission to create the index and upload documents on the recovery service.

## 3. Freeze writers and create the backup

Pause all applications, indexers, and pipelines that can write to the source index. Pause schema changes as well. Wait for in-flight writes to complete and for recent changes to become visible. Keep the source unchanged until backup completes.

Use a new, empty backup directory for each run:

```powershell
python .\embedding-model-migration\python\migrate.py --search-endpoint $sourceEndpoint backup --source $sourceIndex --backup-dir $backupDirectory --source-frozen
```

A successful backup contains `schema.json`, `documents.jsonl`, `keys.jsonl`, and `manifest.json`. The manifest records metadata and checksums. Do not restore unless the backup completed successfully and has a finalized manifest.

Keep the backup private and retain it independently of the recovery service. Once the backup is complete, source writers may resume if appropriate.

## 4. Restore to a new index and verify

Confirm that the target index does not already exist **on the recovery service**. It may have the same name as the source index when the services differ. On a repeat restore, choose another unused target name. Restore with:

```powershell
python .\embedding-model-migration\python\migrate.py --search-endpoint $recoveryEndpoint restore --target $recoveryIndex --backup-dir $backupDirectory
```

The restore process checks backup integrity, recreates and compares the schema, uploads documents in bounded batches, checks individual indexing results, and reads every restored document back. It verifies keys, returned fields, normalized float32 vectors, and total count. Treat any reported failure as a failed restore, even if a partial target index was created.

After restore:

- Confirm the restored document count and schema.
- Test representative keyword and vector queries.
- Confirm that any required query-time vectorizers, external models, indexers, data sources, skillsets, aliases, and application configuration are provisioned separately.

## 5. Optional: deploy recurring synchronization

Use this step only if a continuously reconciled copy is required. The repository’s `index-synchronization` sample synchronizes documents between two existing, compatible indexes. It does not replace independent backups or provide point-in-time recovery.

Review the [index-synchronization README](README.md) for prerequisites, identity permissions, configuration, deployment, networking, and Terraform instructions. The [Terraform configuration](terraform/main.tf) provisions Function hosting, storage, monitoring, identity permissions, and optional private networking; it does not create either Search service or index.

For a **new deployment**, copy the [variable template](terraform/terraform.tfvars.example):

```powershell
Copy-Item .\index-synchronization\terraform\terraform.tfvars.example .\index-synchronization\terraform\terraform.tfvars
```

For an existing deployment, retain its state and edit its existing variable file instead of overwriting it. Fill in the subscription, hosting region, unique name prefix, both Search service resource IDs, and both index names. Before first deployment, set **`schedule_enabled=false`**; the template otherwise enables it. Choose the schedule, deletion policy, and comparison settings using the [variable definitions](terraform/variables.tf). Keep `source_stable=false` for ordinary recurring runs unless ingestion is externally paused through verification.

Set the networking and publishing options **before the first plan**. If the environment requires private storage, set `private_storage=true`. If SCM password publishing is disabled, set `deploy_with_terraform=false`. Follow the [deployment instructions](README.md#deploy-the-recurring-function) for networking and identity prerequisites. Reports in private storage require access from its VNet or a connected network.

Use Terraform 1.9 or later, below 2.0:

```powershell
terraform -chdir=index-synchronization/terraform init
terraform -chdir=index-synchronization/terraform plan -out=deployment.tfplan
terraform -chdir=index-synchronization/terraform apply deployment.tfplan
terraform -chdir=index-synchronization/terraform output
```

Review the plan before applying. These commands load `terraform.tfvars` automatically. When using another variable filename, pass `-var-file=<filename>` to `plan` and `destroy`. Keep state and plans private.

When `deploy_with_terraform=false`, publish the generated ZIP separately with a current Azure CLI that supports Entra publishing:

```powershell
$functionResourceGroup = terraform -chdir=index-synchronization/terraform output -raw resource_group_name
$functionName = terraform -chdir=index-synchronization/terraform output -raw function_app_name
$functionPackage = terraform -chdir=index-synchronization/terraform output -raw function_package_file
az functionapp deployment source config-zip --resource-group $functionResourceGroup --name $functionName --src $functionPackage --build-remote true --timeout 600
```

Republish after runtime code or dependency changes when `deploy_with_terraform=false`. The ZIP generated by Terraform contains source files and requirements, so it needs the remote build shown above. A separately prepared package containing dependencies compatible with the Function’s Linux Python 3.12 runtime under `.python_packages/lib/site-packages` can instead use `--build-remote false`; do not disable the build for a source-only ZIP. For that prebuilt package, include a `.deployment` file at the ZIP root with the following contents so the deployment also explicitly skips a remote build:

```ini
[config]
SCM_DO_BUILD_DURING_DEPLOYMENT = false
```

If publishing fails or stalls, inspect the deployment logs and resolve it before enabling the timer. Wait for deployment to complete and for the Python worker to load the functions; a successful ZIP upload alone is insufficient.

The synchronization sample alone supports `single_page_scan=true` with `scan_page_size=1000` for existing compatible indexes of at most 1,000 documents. This permits an unsortable key for synchronization; it does not relax the requirements of the backup/restore script above. All mirrored fields must remain retrievable, and vectors must be stored.

By default, target-only documents are retained. Enable deletion of extras only if the primary is authoritative and deleting recovery-only documents is intended. A source change during a synchronization run can affect consistency; a successful verified run is the practical recovery point.

Check that the deployed functions are registered:

```powershell
$functionResourceGroup = terraform -chdir=index-synchronization/terraform output -raw resource_group_name
$functionName = terraform -chdir=index-synchronization/terraform output -raw function_app_name
az functionapp function list --resource-group $functionResourceGroup --name $functionName --query '[].name'
```

Expect `scheduled_sync`, `synchronize`, `sync_step`, and `close_run`. A successful deployment or a Function App marked Running does not by itself prove successful synchronization. Search has no transactional snapshot or change feed; concurrent source changes can fail a reconciliation run. The practical recovery point is the last successful verified run, rather than a guaranteed maximum lag of one schedule interval.

Before enabling a recurring schedule:

1. Keep the timer disabled until restore has succeeded and all four deployed functions are registered. Set `sync.mode="sync"` for this repair test.
2. For a controlled test, keep the primary unchanged and modify only the new recovery index: delete one copied document, alter another, and optionally add a test-only extra. Retain the original values so the recovery copy can be repaired if the test fails.
3. Temporarily set `schedule_enabled=true` and `sync.schedule="0 */1 * * * *"`, then plan and apply. This exercises the real timer at the next UTC minute; it does not run immediately on startup.
4. Confirm the run detects and repairs missing and outdated documents. With deletion enabled, confirm extras are removed; otherwise confirm they are reported and retained. Review `index-sync/<pair-id>/<run-id>/summary.json` and its CSV reports. Require `state=completed_sync`, `verification.status=passed`, zero remaining missing/outdated documents, and no remaining extras when deletion is enabled. A `completed_diff` run is report-only.
5. Set the intended schedule, such as `0 */30 * * * *` for every 30 minutes in UTC, keep it enabled, and plan/apply again. Confirm the final settings and observe scheduled execution.


## 6. Operate and clean up

- Monitor synchronization summaries, verification results, and failures.
- Create independent backups before bulk updates or deletes. Synchronization propagates changes; it is not history.
- Retain backups and reports according to your organization’s retention and access policies.
- To stop scheduled synchronization, disable the schedule and allow active runs to finish before cleanup.
- Preserve Terraform state and any required reports or backups before destroying hosting resources.
- Follow the [recovery guidance](README.md#consistency-verification-and-recovery) for interrupted orchestrations and leased locks, and the [cleanup instructions](README.md#clean-up) before destroying resources. Terraform destroys its hosting, report storage, monitoring, and optional networking; it does not manage either Search service.
- Remove recovery services or supporting resources only after confirming they are no longer needed. Check for ongoing charges from Search services, Functions, storage, monitoring, networking, and private endpoints.

## Record execution results

Record the outcome and evidence location for each execution:

- Backup status: `<success/failure and date>`
- Restore status: `<success/failure and date>`
- Verification status: `<passed/failed, document count, query results, and private evidence location>`
- Optional synchronization status: `<not used / enabled / failed>`
- Notes or follow-up actions: `<details>`
