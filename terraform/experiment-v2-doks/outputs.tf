output "worker_node_count" {
  value = 6
}

output "worker_node_size" {
  value = var.node_size
}

output "worker_roles" {
  value = {
    application     = 2
    jaeger_a        = 1
    jaeger_b        = 1
    observability_a = 1
    observability_b = 1
  }
}
