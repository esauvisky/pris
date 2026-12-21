Open Telegram topics to review: `{{topics_path}}` lists {{count}} topics, each with its title, dates and newest messages. {{filter}}

- For each topic decide, given today's date, whether it is finished (answered, done, abandoned, out of date) or still open (in progress, waiting, recurring, upcoming, likely to continue).
- A topic whose newest messages end in a request followed by `harness: turn stopped before it finished`, with nothing after it, was abandoned: the person stopped it and never came back to it. It is finished, whatever date the request names.
- Before closing a topic, make sure its durable knowledge is in the brain, under the same rules as above.
- Close a finished topic with `mcp__pris__close_topic(conversation_id)`. It deletes the topic from the person's Telegram; the transcript stays searchable. When unsure, keep it open.
- List the topics you closed in your summary.
