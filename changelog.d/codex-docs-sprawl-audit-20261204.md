### Fixed — keep Plane UI telemetry dependencies compatible

Constrain the optional Plane UI's OpenTelemetry API to versions that support the
logger interface used by FastAPI, preventing HTTP requests from failing during
telemetry setup.
