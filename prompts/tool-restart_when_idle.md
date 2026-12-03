Schedule a safe restart of the Pris service once no turns are running, using an external helper with a 60 s health check and automatic git rollback on failure.

- `continue_prompt`: required prompt run automatically in this same conversation after a successful restart (verify the change and report the commit id).
- Refused if another conversation has a running turn or a restart is already pending.
- End the turn promptly after calling this tool so the service becomes idle and restarts.
