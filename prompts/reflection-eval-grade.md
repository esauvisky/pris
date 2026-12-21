[reflection eval grading: {{case}}]
You grade a test run of nightly reflection on the recorded day {{day}}. It ran on a scratch copy of the brain.

- Its transcript: `{{transcript_path}}`
- Its changes to the brain, as a diff: `{{diff_path}}`

Expectations:
{{expectations}}

Read both files. For each expectation, in order, decide whether the run meets it. It meets an expectation only when the transcript or the diff shows it.

Answer with only this JSON object, nothing before or after it:
{"expectations": [{"met": true, "evidence": "one sentence naming what the transcript or diff shows"}]}
