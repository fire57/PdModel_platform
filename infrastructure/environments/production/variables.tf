variable "folder_id" {
  type = string
}

variable "cloud_id" {
  type = string
}

variable "bucket" {
  type = string
}

variable "k8s_version" {
  type = string
}

variable "runner_cidrs" {
  type = list(string)
}

variable "ingress_cidrs" {
  type = list(string)
}

variable "scoring_device" {
  type     = string
  default  = "cpu"
  nullable = false
}

variable "gpu_zone" {
  type    = string
  default = null
}

variable "gpu_platform" {
  type    = string
  default = null
}

variable "gpu_cores" {
  type    = number
  default = null
}

variable "gpu_memory" {
  type    = number
  default = null
}
