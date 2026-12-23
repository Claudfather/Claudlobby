### Changed — Plane deadline checks share the real daemon fixture (#1693, #3070)

Two Python cases delay a real Plane request after connection. They check staging, cooldown and recording under the default and extended deadlines without stopping a process or searching the host process list.
