---
name: resume-session
description: Find the earlier session a person wants to continue after they send /resume, let them pick it, and resume it.
---

# Resume a session

The harness starts this turn for `/resume [query]`. The prompt gives the query (possibly empty) and this chat's recent sessions. The turn runs in a throwaway conversation that is deleted when it ends: do no other work in it.

1. **Collect candidates.**
   - The recent sessions listed in the prompt.
   - With a query, `mcp__pris__session_search` with a higher `limit` (e.g. `50`, since matches are per message and the default of 15 can miss sessions). A match needs every word of the search, so run several short searches: the whole query, each distinctive word alone, and translations/synonyms in the household's languages (e.g. `voz` / `voice` / `tts`). Group results by `conversation_id` before ranking. Several searches in one step is fine.
2. **Rank** the grouped candidates by how likely each is the session the person means: the query against the title and the matched snippets first, how many searches hit it second, recency last. Without a query, rank by recency. Drop the clearly unrelated ones.
3. **No candidate:** answer that nothing matched the query, in one line, and stop. Do not call `mcp__pris__ask_user`.
4. **Ask** with `mcp__pris__ask_user`, one question `which session?` (single pick), options the top candidates (up to 6), most likely first, even when there is only one. Each label is `<title> · <dd/mm>` (use the last activity date from the recent list when the session is there, else the newest matching `ts` from `session_search` converted to `dd/mm`), at most 60 characters and unique; its description is the matched snippet or a few words on what the session was about. Remember which conversation id each label stands for.
5. **Resume:** call `mcp__pris__resume_session` with the chosen label's conversation id. When the answer is not one of the labels, treat it as a new query: go back to step 1 once with it.
6. **Answer** with one short line naming the resumed session. The harness switches the chat to it after the turn.
