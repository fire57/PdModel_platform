variable "name" {
  type = string
}

variable "network" {
  type = string
}

variable "subnets" {
  type = map(string)
}

variable "sg" {
  type = string
}

variable "folder" {
  type = string
}

variable "k8s_version" {
  type = string
}

variable "production" {
  type = bool
}

variable "scoring_device" {
  type = string
  validation {
    condition     = contains(["cpu", "cuda"], var.scoring_device)
    error_message = "scoring_device must be cpu or cuda."
  }
}

variable "gpu_zone" {
  type = string
}

variable "gpu_platform" {
  type = string
}

variable "gpu_cores" {
  type = number
}

variable "gpu_memory" {
  type = number
}

variable "log_group" {
  type = string
}

resource "yandex_iam_service_account" "master" { name = "${var.name}-master" }
resource "yandex_iam_service_account" "nodes" { name = "${var.name}-nodes" }
resource "yandex_resourcemanager_folder_iam_member" "master" {
  for_each  = toset(["k8s.clusters.agent", "vpc.publicAdmin", "load-balancer.admin", "logging.writer"])
  folder_id = var.folder
  role      = each.key
  member    = "serviceAccount:${yandex_iam_service_account.master.id}"
}
resource "yandex_kubernetes_cluster" "main" {
  name                    = var.name
  network_id              = var.network
  service_account_id      = yandex_iam_service_account.master.id
  node_service_account_id = yandex_iam_service_account.nodes.id
  network_policy_provider = "CALICO"
  cluster_ipv4_range      = "10.112.0.0/16"
  service_ipv4_range      = "10.96.0.0/16"
  master {
    version            = var.k8s_version
    public_ip          = false
    security_group_ids = [var.sg]
    dynamic "zonal" {
      for_each = var.production ? [] : [sort(keys(var.subnets))[0]]
      content {
        zone      = zonal.value
        subnet_id = var.subnets[zonal.value]
      }
    }
    dynamic "regional" {
      for_each = var.production ? [1] : []
      content {
        region = "ru-central1"
        dynamic "location" {
          for_each = var.subnets
          content {
            zone      = location.key
            subnet_id = location.value
          }
        }
      }
    }
    master_logging {
      enabled                = true
      log_group_id           = var.log_group
      kube_apiserver_enabled = true
      events_enabled         = true
      audit_enabled          = true
    }
  }
  depends_on = [yandex_resourcemanager_folder_iam_member.master]
}
resource "yandex_kubernetes_node_group" "cpu" {
  for_each    = var.subnets
  cluster_id  = yandex_kubernetes_cluster.main.id
  version     = var.k8s_version
  name        = "${var.name}-cpu-${each.key}"
  node_labels = { workload = "cpu" }
  instance_template {
    platform_id = "standard-v3"
    resources {
      cores  = 4
      memory = 8
    }
    boot_disk {
      type = "network-ssd"
      size = 64
    }
    network_interface {
      subnet_ids         = [each.value]
      security_group_ids = [var.sg]
      nat                = false
    }
    container_runtime { type = "containerd" }
  }
  allocation_policy {
    location { zone = each.key }
  }
  scale_policy {
    fixed_scale { size = 1 }
  }
}
moved {
  from = yandex_kubernetes_node_group.gpu
  to   = yandex_kubernetes_node_group.gpu[0]
}

resource "yandex_kubernetes_node_group" "gpu" {
  count       = var.scoring_device == "cuda" ? 1 : 0
  cluster_id  = yandex_kubernetes_cluster.main.id
  name        = "${var.name}-gpu"
  version     = var.k8s_version
  node_labels = { workload = "gpu" }
  node_taints = ["nvidia.com/gpu=present:NoSchedule"]
  instance_template {
    platform_id = var.gpu_platform
    resources {
      cores  = var.gpu_cores
      memory = var.gpu_memory
      gpus   = 1
    }
    boot_disk {
      type = "network-ssd"
      size = 96
    }
    network_interface {
      subnet_ids         = [var.subnets[var.gpu_zone]]
      security_group_ids = [var.sg]
      nat                = false
    }
    container_runtime { type = "containerd" }
  }
  allocation_policy {
    location { zone = var.gpu_zone }
  }
  scale_policy {
    auto_scale {
      min     = 2
      initial = 2
      max     = 7
    }
  }
  lifecycle {
    precondition {
      condition = try(
        contains(keys(var.subnets), var.gpu_zone) && trimspace(var.gpu_platform) != "" &&
        var.gpu_cores > 0 && var.gpu_memory > 0,
        false
      )
      error_message = "CUDA requires a gpu_zone with a configured subnet, gpu_platform and positive gpu_cores and gpu_memory."
    }
  }
}
output "id" { value = yandex_kubernetes_cluster.main.id }
