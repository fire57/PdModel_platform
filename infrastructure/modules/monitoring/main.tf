variable "name" {
  type = string
}

resource "yandex_logging_group" "control_plane" {
  name             = var.name
  retention_period = "168h"
}
output "log_group" { value = yandex_logging_group.control_plane.id }
