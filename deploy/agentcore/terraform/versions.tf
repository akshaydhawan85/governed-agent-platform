terraform {
  required_version = ">= 1.11" # write-only and ephemeral values keep client secrets out of state

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = ">= 6.65" # adds RFC 8693 token exchange to AgentCore OAuth2 credential providers
    }
  }
}

provider "aws" {
  region = var.region

  default_tags {
    tags = {
      project = var.name
    }
  }
}
