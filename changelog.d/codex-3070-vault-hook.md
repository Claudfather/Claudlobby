### Changed — Vault Git guard checks (#3070, #1720, #1725)

The Python tests now run the vault guard hook on the command forms previously checked by the shell harness. They verify that work in a separate or nested project stays permitted while the vault remains protected. The 31 shell checks in `harness/validate-bot-change.sh` are retired with them. The commands are hook inputs only.
