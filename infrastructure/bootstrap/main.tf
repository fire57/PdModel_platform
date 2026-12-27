terraform {
  required_version = ">= 1.10, < 1.13"
  required_providers {
    yandex = {
      source  = "yandex-cloud/yandex"
      version = "= 0.142.0"
    }
  }
}
variable "bucket" {
  type = string
}

variable "folder_id" {
  type = string
}

variable "cloud_id" {
  type = string
}

provider "yandex" {
  cloud_id  = var.cloud_id
  folder_id = var.folder_id
}
resource "yandex_storage_bucket" "state" {
  bucket = var.bucket
  acl    = "private"
  versioning { enabled = true }
  lifecycle { prevent_destroy = true }
}
resource "yandex_ydb_database_serverless" "locks" {
  name = "scoring-state-locks"
  lifecycle { prevent_destroy = true }
}
output "lock_endpoint" { value = yandex_ydb_database_serverless.locks.document_api_endpoint }
output "bucket" { value = yandex_storage_bucket.state.bucket }
