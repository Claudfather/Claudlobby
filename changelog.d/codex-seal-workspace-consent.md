### Added — Resume the original Tailscale approval for a workspace (#3266)

Allow a signed-in workspace to finish its first Tailscale approval on an administrator-provisioned Linux member before it selects a computer. The private entry resumes the original approval and serves the existing directory and host-read protocol for that workspace. Replacing an approval or changing the bound native identity denies access.
