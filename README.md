# Pharos Staking Telegram Bot

A read-only Telegram bot for Pharos native staking. It indexes and reconciles staking state and
provides validator, delegator, epoch and wallet views, configurable alerts and epoch-close digests.
It does not sign staking transactions or move funds.

The project targets mainnet and includes an isolated Atlantic testnet workflow. Security and privacy
review and rollout remain pending; test on Atlantic before considering production use.

## Documentation

- [Docker deployment and operations](./docs/deployment.md)
- [Atlantic testnet deployment and testing](./docs/atlantic-testnet.md)
- [Backup and restore runbook](./docs/runbook-backup.md)
- [Project scope](./project.md), [architecture and configuration](./architecture.md), and
  [milestones and rollout criteria](./tasks.md)
- [ABI validation](./abi_validation.md)
