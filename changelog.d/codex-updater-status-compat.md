### Fixed — report failed units when a browser reopens an update

Browser setup reads progress and failed unit names through a bounded status query, including on computers whose full update record exceeds the child output limit. Earlier browser versions see the failures or receive an unavailable result when the compact status cannot list them all. The original request and full operator diagnostics remain available through `host update status --full`.
