# Engineering guardrails and /learn

| Condition | Practice |
| --- | --- |
| Two processes access a mailbox | Hold an OS file lock across read, validation and write. Bind every writer mutation to the active lease. End a stale writer session immediately. |
| A release or migration script will run on a target | Rehearse the actual entry point in an isolated replica during candidate review and exercise recovery from a partial failure. |
| Rework is limited to three rounds by default | Review every applicable tier before returning one consolidated set of findings. Include a reproducible check and acceptance condition for each defect. |
| Visibility, spending or destructive permissions change | Record the precise scope in the mailbox and obtain direct confirmation from the user in the current writer session. |
| Artifacts will be shared | Scan source, Git history, author fields, paths and packaged bytes. Use generic patterns for home directories, credentials and email addresses. Limit public identity exceptions to an exact approved identity. |
| An agent is waiting for review | Block in the local Python waiter. The reviewer checks every ten minutes, ends idle ticks on `NO_OP` and removes its schedule at terminal state. |
| An external system requires a real trial | Keep hardware or cloud validation pending until directly observed. Record engineering acceptance and external evidence individually. |

## Cross-machine delivery

- Give each role one outbox and one active writer. Order immutable events by logical sequence and role. Use a new project slug for a new history.
- Keep caches outside the installation and scope them to the bridge root and project. Reuse cached events on idle patrols and back off on transient network errors.
- Verify the uploaded manifest before a submission. Match the reviewer verdict to the same phase, gate, commit and digest. Record full-download verification separately from size and MD5 checks.
- Let the storage client handle interactive authentication. Keep account identifiers and login material out of event summaries and published artifacts.

## /learn template

```text
/learn
Condition:
Observed behavior:
Reproduction with synthetic inputs:
General rule:
Regression check:
Evidence and remaining limits:
```

Keep entries portable. Use generic inputs and remove identifying paths, contact details and private project history before sharing a lesson.
