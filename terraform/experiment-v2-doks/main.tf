terraform {
  required_version = "= 1.17.2"

  required_providers {
    digitalocean = {
      source  = "digitalocean/digitalocean"
      version = "= 2.109.0"
    }
  }

  backend "local" {}
}

provider "digitalocean" {}

resource "digitalocean_kubernetes_cluster" "experiment" {
  name                             = var.cluster_name
  region                           = var.region
  version                          = var.kubernetes_version
  auto_upgrade                     = false
  ha                               = false
  destroy_all_associated_resources = true

  tags = ["tcc-experiment-v2"]

  node_pool {
    name       = "application"
    size       = var.node_size
    node_count = 2
    auto_scale = false
    tags       = ["tcc-experiment-v2"]
    labels = {
      "tcc.experiment/role" = "application"
    }
  }

  timeouts {
    create = "45m"
  }
}

resource "digitalocean_kubernetes_node_pool" "jaeger_a" {
  cluster_id = digitalocean_kubernetes_cluster.experiment.id
  name       = "jaeger-a"
  size       = var.node_size
  node_count = 1
  auto_scale = false
  tags       = ["tcc-experiment-v2"]
  labels = {
    "tcc.experiment/role" = "jaeger-a"
  }

  timeouts {
    create = "45m"
  }
}

resource "digitalocean_kubernetes_node_pool" "jaeger_b" {
  cluster_id = digitalocean_kubernetes_cluster.experiment.id
  name       = "jaeger-b"
  size       = var.node_size
  node_count = 1
  auto_scale = false
  tags       = ["tcc-experiment-v2"]
  labels = {
    "tcc.experiment/role" = "jaeger-b"
  }

  timeouts {
    create = "45m"
  }
}

resource "digitalocean_kubernetes_node_pool" "observability_a" {
  cluster_id = digitalocean_kubernetes_cluster.experiment.id
  name       = "observability-a"
  size       = var.node_size
  node_count = 1
  auto_scale = false
  tags       = ["tcc-experiment-v2"]
  labels = {
    "tcc.experiment/role" = "observability-a"
  }

  timeouts {
    create = "45m"
  }
}

resource "digitalocean_kubernetes_node_pool" "observability_b" {
  cluster_id = digitalocean_kubernetes_cluster.experiment.id
  name       = "observability-b"
  size       = var.node_size
  node_count = 1
  auto_scale = false
  tags       = ["tcc-experiment-v2"]
  labels = {
    "tcc.experiment/role" = "observability-b"
  }

  timeouts {
    create = "45m"
  }
}

output "cluster_id" {
  value = digitalocean_kubernetes_cluster.experiment.id
}

output "cluster_name" {
  value = digitalocean_kubernetes_cluster.experiment.name
}

output "kubeconfig" {
  value     = digitalocean_kubernetes_cluster.experiment.kube_config[0].raw_config
  sensitive = true
}
