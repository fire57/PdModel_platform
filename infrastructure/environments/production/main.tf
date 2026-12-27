terraform {
  required_version = ">= 1.10, < 1.13"
  required_providers {
    yandex = {
      source  = "yandex-cloud/yandex"
      version = "= 0.142.0"
    }
  }
}

terraform {
  backend "s3" {
    key                         = "scoring/production/terraform.tfstate"
    region                      = "ru-central1"
    skip_credentials_validation = true
    skip_region_validation      = true
    skip_requesting_account_id  = true
    skip_s3_checksum            = true
    use_path_style              = true
  }
}
provider "yandex" {
  folder_id = var.folder_id
  cloud_id  = var.cloud_id
  zone      = var.gpu_zone
}
locals { name = "scoring-production" }
module "network" {
  source        = "../../modules/network"
  name          = local.name
  runner_cidrs  = var.runner_cidrs
  ingress_cidrs = var.ingress_cidrs
  subnets       = { ru-central1-a = "10.40.0.0/24", ru-central1-b = "10.41.0.0/24", ru-central1-d = "10.42.0.0/24" }
}
module "storage" {
  source = "../../modules/storage"
  name   = local.name
  folder = var.folder_id
  bucket = var.bucket
}
module "monitoring" {
  source = "../../modules/monitoring"
  name   = local.name
}
module "kubernetes" {
  source         = "../../modules/kubernetes"
  name           = local.name
  network        = module.network.network
  subnets        = module.network.subnets
  sg             = module.network.security_group
  folder         = var.folder_id
  k8s_version    = var.k8s_version
  production     = true
  scoring_device = var.scoring_device
  gpu_zone       = var.gpu_zone
  gpu_platform   = var.gpu_platform
  gpu_cores      = var.gpu_cores
  gpu_memory     = var.gpu_memory
  log_group      = module.monitoring.log_group
}
output "cluster_id" { value = module.kubernetes.id }
output "artifacts" { value = module.storage.bucket }
