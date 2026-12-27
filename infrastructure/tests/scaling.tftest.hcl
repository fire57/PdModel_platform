mock_provider "yandex" {}

override_resource {
  target          = module.kubernetes.yandex_iam_service_account.master
  override_during = plan
  values          = { id = "test-master" }
}

override_resource {
  target          = module.kubernetes.yandex_iam_service_account.nodes
  override_during = plan
  values          = { id = "test-nodes" }
}

variables {
  cloud_id      = "test-cloud"
  folder_id     = "test-folder"
  bucket        = "scoring-artifacts-test"
  runner_cidrs  = ["10.0.0.0/24"]
  ingress_cidrs = ["10.1.0.0/24"]
  k8s_version   = "1.32"
}

run "cpu" {
  command = plan
}

run "cuda" {
  command = plan
  variables {
    scoring_device = "cuda"
    gpu_platform   = "gpu-standard-v2"
    gpu_zone       = "ru-central1-a"
    gpu_cores      = 8
    gpu_memory     = 48
  }
}
