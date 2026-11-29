variable "cluster_name" {
  type        = string
  description = "Unique, run-owned DOKS cluster name."

  validation {
    condition     = can(regex("^tcc-experiment-v2-[0-9a-f]{8}$", var.cluster_name))
    error_message = "cluster_name must use the generated tcc-experiment-v2-<8 lowercase hex> format."
  }
}

variable "region" {
  type        = string
  description = "DigitalOcean region slug for this DOKS run."

  validation {
    condition     = can(regex("^[a-z0-9-]+$", var.region))
    error_message = "region must be a DigitalOcean region slug."
  }
}

variable "kubernetes_version" {
  type        = string
  description = "Exact DigitalOcean Kubernetes version slug."

  validation {
    condition     = can(regex("^[0-9]+\\.[0-9]+\\.[0-9]+-do\\.[0-9]+$", var.kubernetes_version))
    error_message = "kubernetes_version must be an exact DOKS slug such as 1.35.1-do.0."
  }
}

variable "node_size" {
  type        = string
  description = "CPU-Optimized 4 vCPU/8 GiB DOKS worker plan."
  default     = "c-4"

  validation {
    condition     = var.node_size == "c-4"
    error_message = "The validated six-node placement currently supports only c-4 workers."
  }
}
