### Removed — the published read entry and the workspace network reader

There is now one way for a browser to reach a computer: each browser signs in to Tailscale itself and talks to the computer's private service. The two older ways are gone, with no replacement command: the read entry a computer published for one workspace (`host owner serve-workspace-read-entry`, `host owner workspace-status --entry-preflight`), and the workspace connector that read a computer's rooms from the network (`host owner allow-workspace-connector`, the `/api/owner/connected/enrollment` route, and the setup guide's connector and attachment steps).

Nothing changes for a browser that already reads or acts on a computer, or for the services ordinary setup installs. No admin approval is needed because of this change, and no stored record is deleted.

A Linux computer that once tried the published read entry may still have its two system services. The read entry can no longer start, so systemd keeps retrying it until a person stops both on that computer:

```sh
sudo systemctl disable --now claudlobby-workspace-read-entry.service claudlobby-workspace-connector.service
```

Ordinary setup never installed these services. Each needed its own admin approval, so most computers have neither.

### Changed — `host owner revoke-workspace-connector` removes an approval stored by an earlier version

An approval from an earlier version stays in the owner database until a person removes it. It lets nobody read or act. `host owner revoke-workspace-connector` still shows the approved node, asks, and removes it with the credentials stored beside it.
