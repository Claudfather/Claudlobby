### Changed — workspace reads accept a website session identifier

Workspace directory and attached target read receivers accept a signed canonical session identifier alongside the previous ticket shape during rollout. The website issuer continues to check current access through the existing introspection endpoints. Update the connectors serving these reads before enabling session-bound issuance on the website.
