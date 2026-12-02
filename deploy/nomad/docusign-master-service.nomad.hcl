variable "env" {
  type        = string
  description = "Target deployment environment (dev | stage | prod)"
  default     = "dev"
}

variable "image_tag" {
  type        = string
  description = "Container image tag to deploy"
  default     = "latest"
}

job "docusign-master-service" {
  datacenters = ["dc1"]
  type        = "service"

  group "api" {
    count = 1

    network {
      port "http" {
        to = 8000
      }
    }

    service {
      name = "docusign-master-service-${var.env}"
      port = "http"

      check {
        type     = "http"
        path     = "/api/health"
        interval = "15s"
        timeout  = "5s"
      }
    }

    task "migrate" {
      lifecycle {
        hook    = "prestart"
        sidecar = false
      }

      driver = "docker"

      config {
        image   = "your-registry/docusign-master-service:${var.image_tag}"
        command = "alembic"
        args    = ["upgrade", "head"]
      }

      vault {
        policies = ["docusign-master-service-${var.env}"]
      }

      template {
        data = <<EOH
{{ with secret (printf "secrets/data/docusign/docusign-master-service-%s" "${var.env}") }}
APP_ENV={{ .Data.data.APP_ENV }}
DATABASE_URL={{ .Data.data.DATABASE_URL }}
{{ end }}
EOH
        destination = "secrets/migrate.env"
        env         = true
      }
    }

    task "docusign-master-service" {
      driver = "docker"

      config {
        image = "your-registry/docusign-master-service:${var.image_tag}"
        ports = ["http"]
      }

      vault {
        policies = ["docusign-master-service-${var.env}"]
      }

      template {
        data = <<EOH
{{ with secret (printf "secrets/data/docusign/docusign-master-service-%s" "${var.env}") }}
APP_ENV={{ .Data.data.APP_ENV }}
LOG_LEVEL={{ .Data.data.LOG_LEVEL }}
DEBUG=false
DATA_DIR=/app/data
DATABASE_URL={{ .Data.data.DATABASE_URL }}
DOCUSIGN_INTEGRATION_KEY={{ .Data.data.DOCUSIGN_INTEGRATION_KEY }}
DOCUSIGN_USER_ID={{ .Data.data.DOCUSIGN_USER_ID }}
DOCUSIGN_PRIVATE_KEY={{ .Data.data.DOCUSIGN_PRIVATE_KEY }}
DOCUSIGN_AUTH_SERVER={{ .Data.data.DOCUSIGN_AUTH_SERVER }}
MINIO_ENDPOINT={{ .Data.data.MINIO_ENDPOINT }}
MINIO_BUCKET={{ .Data.data.MINIO_BUCKET }}
MINIO_ACCESS_KEY={{ .Data.data.MINIO_ACCESS_KEY }}
MINIO_SECRET_KEY={{ .Data.data.MINIO_SECRET_KEY }}
MINIO_SECURE={{ .Data.data.MINIO_SECURE }}
HMAC_ENABLED=true
HMAC_SECRET_KEY_CORE={{ .Data.data.HMAC_SECRET_KEY_CORE }}
HMAC_SECRET_KEY_ENGINEER={{ .Data.data.HMAC_SECRET_KEY_ENGINEER }}
HMAC_CLIENT_CONFIG={{ .Data.data.HMAC_CLIENT_CONFIG }}
ENCRYPTION_KEY={{ .Data.data.ENCRYPTION_KEY }}
{{ end }}
EOH
        destination = "secrets/app.env"
        env         = true
      }

      resources {
        cpu    = 500
        memory = 1024
      }
    }
  }
}
