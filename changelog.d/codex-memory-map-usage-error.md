### Fixed — malformed memory migration mappings return a usage error (#2959)

`claudlobby migration memory --map` now rejects a mapping without a colon or with a blank source pattern or bot name before copying any files. It exits 2 without printing the supplied mapping.
