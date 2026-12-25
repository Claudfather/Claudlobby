### Fixed — Read the selected Plane database when its path contains URI characters (#2145)

Read-only Plane connections opened through `claudlobby.plane.db.connect_ro` now
treat `%`, `?` and `#` in installation paths literally.
Previously a lookup under `floor%20one` could read the database under `floor one`.
