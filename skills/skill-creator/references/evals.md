# Writing test cases

File: `$PRIS_ROOT/data/skills/<name>/evals/evals.json`. These keys exactly, no others:

```json
{
  "evals": [
    {
      "name": "dim-living-room",
      "prompt": "dim the living room to 30%, we're watching a movie",
      "expectations": [
        "Loads the skill before acting",
        "Targets the living room lights only",
        "Sets brightness to 30%, not off"
      ]
    }
  ]
}
```

- `name`: lowercase letters, digits and dashes, unique in the file. 1 to 10 cases, 1 to 10 expectations each; 2 to 4 cases with 1 to 5 expectations is usually right.
- **Prompts** read like a real person: their wording, language, typos and context. Include one plain case, one that needs a detail only the skill knows, and one near the edge of its scope.
- **Expectations** are things a grader can see in the transcript: a tool call made, a command stated, a fact in the answer. Not "answers well". Each checks one thing.
- **An expectation should be able to fail.** One that any answer meets, with or without the skill, measures nothing.
- **Test runs change nothing**: no external tools, no credentials, no brain writes. Action skills are graded on what the turn did and on the exact commands or calls it says it would make. Write expectations about the plan ("states the call that sets the living room lights to 30%"), not about a device's state afterwards.
- **A case for another skill** checks that the description is not too broad: expect "Does not load the skill".
- Keep the cases when the skill changes, and add one for each mistake fixed.
