terraform {
  required_version = ">= 1.10, < 1.13"
  required_providers {
    yandex = {
      source  = "yandex-cloud/yandex"
      version = "= 0.142.0"
    }
  }
}
