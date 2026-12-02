<#
.SYNOPSIS
    Windows PowerShell developer helper for docusign-master-service.
.EXAMPLE
    .\scripts\dev.ps1 test
    .\scripts\dev.ps1 lint
    .\scripts\dev.ps1 up
#>
param(
    [Parameter(Mandatory = $true, Position = 0)]
    [ValidateSet("up", "down", "migrate", "test", "lint", "smoke", "logs")]
    [string]$Task
)

$ErrorActionPreference = "Stop"

switch ($Task) {
    "up" {
        docker compose up --build -d
    }
    "down" {
        docker compose down
    }
    "migrate" {
        python -m alembic upgrade head
    }
    "test" {
        python -m pytest --cov=app --cov-report=term-missing -v
    }
    "lint" {
        python -m ruff check app tests scripts
        python -m mypy app
    }
    "smoke" {
        python scripts/smoke_phase2.py
    }
    "logs" {
        docker compose logs -f app
    }
}
