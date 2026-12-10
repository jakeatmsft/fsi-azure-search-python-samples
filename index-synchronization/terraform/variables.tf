variable "subscription_id" {
  description = "Azure subscription in which to create the Function's resources."
  type        = string

  validation {
    condition     = can(regex("^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$", var.subscription_id))
    error_message = "subscription_id must be an Azure subscription UUID."
  }
}

variable "location" {
  description = "Azure region for the Function, hosting plan, storage, and monitoring."
  type        = string
  default     = "westus2"
}

variable "name_prefix" {
  description = "Prefix for the new deployment's resource names. Choose a different prefix for each deployment."
  type        = string
  default     = "index-sync"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,22}[a-z0-9]$", var.name_prefix))
    error_message = "Use 3-24 lowercase letters, digits, or hyphens; start with a letter and end with a letter or digit."
  }
}

variable "service_plan_sku" {
  description = "Dedicated Linux App Service plan SKU. Always On is enabled for the periodic timer."
  type        = string
  default     = "B1"

  validation {
    condition     = contains(["B1", "B2", "B3", "S1", "S2", "S3", "P1v3", "P2v3", "P3v3"], var.service_plan_sku)
    error_message = "Choose a supported dedicated plan SKU: B1-B3, S1-S3, or P1v3-P3v3."
  }
}

variable "primary_search_service_id" {
  description = "Resource ID of the existing primary Azure AI Search service (Azure public cloud)."
  type        = string

  validation {
    condition     = can(regex("(?i)^/subscriptions/[0-9a-f-]{36}/resourceGroups/[^/]+/providers/Microsoft.Search/searchServices/[a-z0-9-]+$", var.primary_search_service_id))
    error_message = "Provide a complete Microsoft.Search/searchServices resource ID without a trailing slash."
  }
}

variable "primary_index_name" {
  description = "Name of the existing primary index."
  type        = string

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9_-]{1,127}$", var.primary_index_name))
    error_message = "Provide a valid Search index name, 2-128 characters long."
  }
}

variable "dr_search_service_id" {
  description = "Resource ID of the existing DR Azure AI Search service, in the same Entra tenant."
  type        = string

  validation {
    condition     = can(regex("(?i)^/subscriptions/[0-9a-f-]{36}/resourceGroups/[^/]+/providers/Microsoft.Search/searchServices/[a-z0-9-]+$", var.dr_search_service_id))
    error_message = "Provide a complete Microsoft.Search/searchServices resource ID without a trailing slash."
  }
}

variable "dr_index_name" {
  description = "Name of the existing DR index."
  type        = string

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9_-]{1,127}$", var.dr_index_name))
    error_message = "Provide a valid Search index name, 2-128 characters long."
  }

  validation {
    condition     = lower(var.primary_search_service_id) != lower(var.dr_search_service_id) || var.primary_index_name != var.dr_index_name
    error_message = "Primary and DR must identify different indexes."
  }
}

variable "schedule_enabled" {
  description = "Enable the recurring timer. Set false to pause new scheduled runs; active orchestrations continue."
  type        = bool
  default     = true
}

variable "private_storage" {
  description = "Use private Blob, Queue, and Table endpoints and Function VNet integration."
  type        = bool
  default     = false
}

variable "deploy_with_terraform" {
  description = "Use provider SCM password publishing. Set false when SCM basic auth is disabled; publish the generated ZIP with Azure CLI Entra authentication."
  type        = bool
  default     = true
}

variable "sync" {
  description = "Synchronization settings. schedule is a six-field Functions NCRONTAB expression in UTC."
  type = object({
    schedule             = optional(string, "0 */30 * * * *")
    mode                 = optional(string, "sync")
    delete_extras        = optional(bool, false)
    version_field        = optional(string, "")
    source_stable        = optional(bool, false)
    single_page_scan     = optional(bool, false)
    scan_page_size       = optional(number, 200)
    compare_page_size    = optional(number, 200)
    write_batch_size     = optional(number, 100)
    max_write_attempts   = optional(number, 5)
    verify_attempts      = optional(number, 6)
    verify_delay_seconds = optional(number, 10)
  })
  default = {}

  validation {
    condition     = !var.sync.single_page_scan || var.sync.scan_page_size == 1000
    error_message = "single_page_scan requires scan_page_size=1000 and indexes of at most 1000 documents."
  }

  validation {
    condition     = length(regexall("\\S+", var.sync.schedule)) == 6
    error_message = "sync.schedule must contain six NCRONTAB fields: second, minute, hour, day, month, day-of-week."
  }

  validation {
    condition     = contains(["diff", "sync"], var.sync.mode)
    error_message = "sync.mode must be diff or sync."
  }

  validation {
    condition = alltrue([
      for size in [var.sync.scan_page_size, var.sync.compare_page_size, var.sync.write_batch_size] :
      size >= 1 && size <= 1000 && floor(size) == size
    ])
    error_message = "Page and batch sizes must be integers from 1 through 1000."
  }

  validation {
    condition = (
      var.sync.max_write_attempts >= 1 && var.sync.max_write_attempts <= 10 && floor(var.sync.max_write_attempts) == var.sync.max_write_attempts &&
      var.sync.verify_attempts >= 1 && var.sync.verify_attempts <= 30 && floor(var.sync.verify_attempts) == var.sync.verify_attempts &&
      var.sync.verify_delay_seconds >= 1 && var.sync.verify_delay_seconds <= 60 && floor(var.sync.verify_delay_seconds) == var.sync.verify_delay_seconds
    )
    error_message = "Use integer write attempts (1-10), verification attempts (1-30), and verification delay seconds (1-60)."
  }
}

variable "tags" {
  description = "Additional resource tags."
  type        = map(string)
  default     = {}
}
