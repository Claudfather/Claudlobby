### Fixed — the phone layout's stylesheet loads in the connected workspace

The phone layout used three CSS functions the connected workspace does not load. It now uses plain values instead (the safe-area insets were always zero there), and a test keeps the view's stylesheets to the functions the connected workspace admits.
