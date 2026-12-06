Delete a scheduled job by `job_id`. Returns `{"deleted": job_id}`. Errors on unknown `job_id`; another person's job is unknown without the permission to manage everyone's recurring events.
