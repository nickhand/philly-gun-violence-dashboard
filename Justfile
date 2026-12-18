set shell := ["bash", "-c"]
set dotenv-load := true

# Configuration consumed by packages/aws-batch-scraper/just/aws-batch-scraper.just.
aws_batch_scraper_cli_dir := "packages/etl"
aws_batch_scraper_cli := "gv-dashboard-etl"
aws_batch_scraper_cli_group := "courts"
aws_batch_scraper_dockerfile := "packages/etl/Dockerfile"
aws_batch_scraper_browser_lock_script := "packages/etl/scripts/render_chrome_lock.py"
# BEGIN GENERATED: chrome-lock-release-contract
aws_batch_scraper_required_sbom_packages := "python:playwright=1.66.1,deb:google-chrome-stable=159.0.8154.112-1,deb:libcurl3t64-gnutls=8.18.0-1ubuntu2.9,deb:libx11-6=2:1.8.13-1ubuntu0.1,deb:librsvg2-2=2.61.3+dfsg-3ubuntu0.1,deb:libpng16-16t64=1.6.57-1ubuntu0.1,deb:libaom3=3.13.1-2ubuntu0.1,deb:bubblewrap=0.12.0-0philly1,deb:ca-certificates=20261130ubuntu0.26.04.1,deb:libnss3=2:3.120-1ubuntu2.2,deb:liblzma5=5.8.3-1ubuntu0.1,deb:zlib1g=1:1.3.dfsg+really1.3.1-1ubuntu3.2,deb:libbrotli1=1.2.0-3ubuntu0.1,deb:apt=3.2.2ubuntu0.1,deb:libapt-pkg7.0=3.2.2ubuntu0.1,deb:libpcre2-8-0=10.46-1ubuntu0.1,deb:login.defs=1:4.17.4-2ubuntu3.2,deb:passwd=1:4.17.4-2ubuntu3.2,deb:perl-base=5.40.1-7ubuntu0.7,deb:libheif1=1.21.2-3ubuntu0.8,deb:libheif-plugin-aomdec=1.21.2-3ubuntu0.8,deb:libc6=2.43-2ubuntu2.8,deb:libc-bin=2.43-2ubuntu2.8,binary:node=26.15.1"
aws_batch_scraper_chrome_executable_sha256 := "sha256:7df67a50442c15712d49a3d39bb9425d9c634cd1cb3f507546de3177807e85c7"
# END GENERATED: chrome-lock-release-contract
aws_batch_scraper_chrome_sandbox_scan_args := "--forbid-chrome-sandbox --forbid-setuid-setgid-files"
aws_batch_scraper_release_evidence_root := ".artifacts/aws-batch-scraper/releases"
import "packages/api/just/api.just"
import "packages/aws-batch-scraper/just/aws-batch-scraper.just"
import "packages/etl/just/etl.just"
import "frontend/just/frontend.just"
import "just/data.just"
import "just/python.just"

# Show available recipes
[private]
default:
	@just --list

# Launch both UI and API dev servers in parallel (kills existing processes first)
[group: "dev"]
dev:
	-lsof -ti:8000 | xargs kill -9 2>/dev/null || true
	-lsof -ti:5173 | xargs kill -9 2>/dev/null || true
	@just api-dev & just ui-dev
