# CloudNativePG checkout database fixture

## TL;DR

- Run the database fixture with the two exact Linux AMD64 image digests on a local Docker engine.
- The fixture uses an internal Docker network, a disposable PostgreSQL data volume and synthetic credentials.
- The first install checks verified TLS and ownership, provisions both applications, runs the pinned migrator and verifies the ledger and grants.
- The repeat uses the application logins in read-only transactions and verifies retained state.

## Run the fixture

List the immutable dependencies offline before staging the exact image digests through approved registry access.

```bash
uv run --locked --offline python -m tests.integration.cloudnativepg_checkout_database --images
uv run --locked --offline python -m tests.integration.cloudnativepg_checkout_database --execute
```

The execution requires OpenSSL and a local Docker engine. It uses the verified local socket for every Docker command, including cleanup. It publishes no ports and removes only its own labeled containers, anonymous PostgreSQL volume and network. The fixture keeps the mounted certificate, public CA bundles and HBA configuration in a private host directory and sets their modes explicitly. Private keys remain mode 0600. The selected [pins](../gitops/environments/cloudnativepg-checkout/preparation/pins.json) identify the Infrastructure rehearsal revision from [Infrastructure PR #214][infrastructure-pr], CloudNativePG 1.30.1, the PostgreSQL 17 image used for both server and `psql`, and the reviewed Control Plane source and image used in PR #447. Infrastructure merged the reviewed provider change as `377ffd443beb1a9a8a475d96c9580315467b3fc1`.

Run the retained checkout compatibility fixture independently with `make named-checkout-database-check`. [Retained fixture prerequisites](development/harness.md#named-checkout-preparation-fixtures)

## Handoff and database stages

`bootstrap.sql` is the secret-free application bootstrap input. CloudNativePG creates the application role and database first. The SQL transfers `perfeng` ownership to `postgres`, leaves the application bootstrap login with `CREATEDB` and installs the fixed DBA-owned routines in a protected schema. The fixture imitates that ordering and a private SCRAM credential reconciliation, then restarts PostgreSQL and checks the resulting identities. The candidate HBA allows each role to connect only to its intended database and refuses plaintext and TCP `postgres` login. Its reviewed Pod subnet is replaced with the fixture's internal subnet.

The ordered first-install helper checks that all four distinct credentials are present before invoking either writer. It passes only the inputs needed by each stage. Preparation uses the mounted public CA and its independently reviewed SHA-256 digest.

1. Run `prepare.sh admission first-install` with the provisioning credential before either writer. The admission transaction checks the owner of `perfeng`, the provisioner's role memberships and effective database privileges, and both applications' absence.
2. Run `prepare.sh keycloak first-install` and `prepare.sh control-roles first-install` with the provisioning credential and the stage's application inputs. The writers recheck under the shared advisory lock. Keycloak preparation holds the same session through closed database creation and guarded finalization. The finalizer checks the reserved database OID and role OID before transferring ownership, restricting the ACL and opening connections.
3. Prove Control Plane quiescence through the workload owner. Run `prepare.sh migration-admission first-install` with the migration identity immediately before launching the selected image's native `/usr/local/bin/migrate` entrypoint. This check verifies schema absence and refuses a live runtime database session. The native migration selector checks the mounted CA digest before launch. The migrator verifies the serving certificate and its hostname. The fixture proves these two checks independently. The controller slice supplies the workload observation and launch binding.
4. Run `prepare.sh qualification first-install`, then `prepare.sh runtime-grants first-install`. The stage runner uses the reviewed [ledger and grant contracts](../gitops/environments/checkout-439/preparation) from read-only mounts.

A reviewed repeat omits the provisioning credential and selects no migration invocation. Run the Keycloak, Control Plane roles, qualification and runtime grants stages with `repeat`. The grants stage checks effective privileges read-only, including excess callable routines and sequence privileges. The fixture compares credentials, owners, database and role identities, ledger and ACLs before and after the repeat and refuses seeded drift.

## Evidence and recovery

The fixture captures stage output, postmaster output and every PostgreSQL CSV record within a 16 MiB limit per command. It fails if the limit is exceeded. It scans the output for synthetic credentials on both success and induced inner-DDL failure. The writer uses the extended query protocol with parameters bound by the exact `psql` image. The provisioning login disables outer bind-value logging, and the private role creation routine suppresses inner statement logging and replaces raw errors with a fixed message. Apply the [reviewed PostgreSQL parameters](../gitops/environments/cloudnativepg-checkout/preparation/postgresql-parameters.json) before bootstrap. Transaction sampling can retain a decision made before transaction-local suppression. Bootstrap and each password-bearing call check the selected logging policy. The fixture exercises statement logging and refuses an unsafe debug-plan override before binding any password. A mismatch stops password use and requires operator review of the configured parameters. Qualification replayed the captured PostgreSQL CSV through CloudNativePG 1.30.1's own log decorator and JSON writer with the instance-manager logging flags. The replay compared the records and scanned the resulting JSON for the same synthetic markers. [Pinned log implementation][operator-log] · [Instance logging setup][operator-flags]

Real CloudNativePG and Argo CD reconciliation, workload quiescence and Job output collection are part of [Environment #449][controller-issue].

For interrupted Keycloak creation, preserve the role-only state or closed database and its pending creation identity. A new session cannot finalize the interrupted attempt. Preserve the retained catalog and sanitized stage evidence and obtain a DBA decision before any retry. [Fixture diagnostics](troubleshooting.md#named-checkout-fixture-refusals)

[infrastructure-pr]: https://github.com/stanimirivanov/k8s-infrastructure/pull/214
[controller-issue]: https://github.com/stanimirivanov/perfeng-environment/issues/449

[operator-log]: https://github.com/cloudnative-pg/cloudnative-pg/tree/v1.30.1/pkg/management/postgres/logpipe
[operator-flags]: https://github.com/cloudnative-pg/cloudnative-pg/blob/v1.30.1/cmd/manager/main.go
