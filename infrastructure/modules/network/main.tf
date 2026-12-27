variable "name" {
  type = string
}

variable "subnets" {
  type = map(string)
}

variable "runner_cidrs" {
  type = list(string)
}

variable "ingress_cidrs" {
  type = list(string)
}

resource "yandex_vpc_network" "main" { name = var.name }
resource "yandex_vpc_gateway" "nat" {
  name = var.name
  shared_egress_gateway {}
}
resource "yandex_vpc_route_table" "egress" {
  network_id = yandex_vpc_network.main.id
  static_route {
    destination_prefix = "0.0.0.0/0"
    gateway_id         = yandex_vpc_gateway.nat.id
  }
}
resource "yandex_vpc_subnet" "zones" {
  for_each       = var.subnets
  name           = "${var.name}-${each.key}"
  zone           = each.key
  network_id     = yandex_vpc_network.main.id
  v4_cidr_blocks = [each.value]
  route_table_id = yandex_vpc_route_table.egress.id
}
resource "yandex_vpc_security_group" "cluster" {
  name       = var.name
  network_id = yandex_vpc_network.main.id
  ingress {
    protocol          = "ANY"
    predefined_target = "self_security_group"
  }
  ingress {
    protocol       = "ANY"
    v4_cidr_blocks = ["10.96.0.0/16", "10.112.0.0/16"]
  }
  ingress {
    protocol       = "TCP"
    port           = 443
    v4_cidr_blocks = var.runner_cidrs
  }
  ingress {
    protocol          = "TCP"
    from_port         = 30000
    to_port           = 32767
    predefined_target = "loadbalancer_healthchecks"
  }
  ingress {
    protocol       = "TCP"
    port           = 30443
    v4_cidr_blocks = var.ingress_cidrs
  }
  egress {
    protocol       = "ANY"
    v4_cidr_blocks = ["0.0.0.0/0"]
  }
}
output "network" { value = yandex_vpc_network.main.id }
output "subnets" { value = { for z, s in yandex_vpc_subnet.zones : z => s.id } }
output "security_group" { value = yandex_vpc_security_group.cluster.id }
