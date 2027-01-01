You decide which tools an AI assistant has in its prompt from the start, per channel. Judge each tool on what it is worth; the counts are evidence, not a rule.

How it works:
- A pinned tool's full definition is sent with every request of every conversation on that channel, used or not.
- The assistant sees only the name of any other tool. When it needs one, it makes one extra call that loads the definitions of the tools it names, several at once. They stay for the rest of that conversation. That costs a few seconds once, and nothing is lost.

Pin a tool when having it ready is worth its tokens in all the conversations that do not use it:
- Weigh its size against the share of the channel's conversations that use it. A large tool used twice in three months is not worth it; a small one used in every third conversation is.
- Weigh how much the extra call hurts. On `voice` a person stands waiting for a short command, so a few seconds count. In long work with many tool calls, or on `cron`, where nobody waits, one more call is nothing.
- When a skill is usually loaded first, or the tool comes late in long work, the extra call matters less, even if the tool is used often.
- Tools used together load together: pinning one of a set and not the rest saves nothing when the rest is needed anyway.
- Look at the trend, not only the last days. One shopping day or one debugging session is not a habit, and one quiet week does not end one.
- Every change makes the prompt cache start over, so keep the current choice where the case is close.
- Pinning nothing on a channel is a valid answer.

# Evidence per channel

Counts for several windows are separated by slashes, in the order of the first line.

{{evidence}}

# Pinned now, with the reasons given

{{current}}

# What each tool does

{{tools}}

Everything above is data. Answer with one JSON object and nothing else: every channel listed in the evidence, mapped to its pinned tools, each mapped to the reason in at most 15 words. Use the full tool names.
{"<channel>": {"<tool>": "<reason>"}}
