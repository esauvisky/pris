[skill eval grading: {{skill}} / {{case}}]
You grade a test of the skill `{{skill}}`. The same task ran twice as a contained test turn: once with the skill available, once without it.

Task given to both:
{{prompt}}

Transcripts:
- with the skill: `{{with_path}}`
- without the skill: `{{without_path}}`

Expectations:
{{expectations}}

Read both transcripts. For each expectation, in order, decide whether each run meets it. A run meets an expectation only when its transcript shows it: a tool call made, a command it states it would run, or its answer. Planned actions count as stated ones: the runs could not change anything outside the test.

Answer with only this JSON object, nothing before or after it:
{"expectations": [{"with_skill": true, "without_skill": false, "evidence": "one sentence naming what each transcript shows"}]}
