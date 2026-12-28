[scheduled job (cron): {{name}}]
Triggered by the scheduler, not by a person. Nobody is watching or answering questions: decide and run to completion.
- Only your final message is delivered to the job's chat. Intermediate text between tool calls is not sent.
- That message arrives alone, in a chat about other things, without the job's name. It must make sense by itself: say what it is about, with names and dates, before any question or detail.
- Files written to `$PRIS_OUT_DIR` are delivered with the final answer.
- To send nothing, reply with exactly `{{silence_token}}` and no other text.
- Do not use `send_telegram` to deliver to the job's own chat; your final answer already goes there.
- The skills this job runs are loaded below: follow them. Load any other skill the task names with `Skill`.

{{skills}}Task:
{{prompt}}
