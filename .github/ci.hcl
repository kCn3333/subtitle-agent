group "default" {
  targets = ["deps", "audit", "test", "app", "ocr"]
}

target "_python" {
  context = "."
  platforms = ["linux/amd64"]
  cache-from = ["type=gha,scope=app-deps"]
  output = ["type=cacheonly"]
}

# Export the shared dependency layers only, without sources or test results.
target "deps" {
  inherits = ["_python"]
  target = "test-deps"
  cache-to = ["type=gha,scope=app-deps,mode=min,ignore-error=true"]
}

target "audit" {
  inherits = ["_python"]
  target = "audit"
  no-cache-filter = ["audit"]
}

target "test" {
  inherits = ["_python"]
  target = "test"
  args = { PYTEST_WORKERS = "4" }
  no-cache-filter = ["test"]
}

target "app" {
  inherits = ["_python"]
  target = "runtime"
  tags = ["subtitle-agent:test"]
  output = ["type=docker"]
}

target "ocr" {
  context = "."
  dockerfile = "Dockerfile.ocr"
  platforms = ["linux/amd64"]
  tags = ["subtitle-agent-ocr:test"]
  output = ["type=docker"]
  cache-from = ["type=gha,scope=ocr"]
  cache-to = ["type=gha,scope=ocr,mode=min,ignore-error=true"]
}
