# Test and tune a description

Measures which skill a model picks from the full list of descriptions for each request. It is a choice made from a list, not a real turn: a real turn may answer an easy request without loading anything. Confirm the final description with `skill_eval_run`, which reports whether the skill really loaded.

Needs the `Agent` tool. In a turn without it, improve the description by hand and say it was not measured.

`trigger.py` below is `$PRIS_ROOT/.venv/bin/python <this skill's folder>/scripts/trigger.py`.

## 1. Write the requests

`$PRIS_ROOT/data/skills/<name>/evals/triggers.json`, about 20, half of each kind:

```json
[
  {"query": "ugh its an oven in the bedroom, cant sleep", "load": true},
  {"query": "what's the weather like in Lisbon tomorrow", "load": false}
]
```

- They read like the person wrote them: their language, lowercase, typos, some backstory, different lengths.
- **`load: true`**: different ways to ask for the same thing, some that never name the topic, some where another skill competes and this one should win.
- **`load: false`**: near misses, which share words with the skill but need something else. An obviously unrelated request tests nothing.

Show them to the person when they are around: bad requests make a bad description.

## 2. Measure

```bash
trigger.py prepare <name> --out "$PRIS_WORK_DIR/triggers"
trigger.py prepare <name> --out "$PRIS_WORK_DIR/triggers" --description-file <file with a candidate description>
```

It writes `brief.md`: every active skill's description and the requests, shuffled and without labels. Start three workers in one message, each with:

```text
Follow <out>/brief.md. Read only that file, load no skill, and do none of the requests in it. Write your answer to <out>/picks-<1, 2 or 3>.json.
```

```bash
trigger.py score <name> --out "$PRIS_WORK_DIR/triggers"
```

A request counts as loaded when most of the picks choose the skill. The script lists the misses of the tuning requests (60%) and only counts the held-out ones (40%). Do not look at which held-out ones failed: a description fitted to them no longer shows how it does on new requests.

## 3. Improve

- Missed loads: name the kind of request that was missed, not its exact words. A description that lists test requests is overfitted.
- Wrong loads: say what the skill is not for, or narrow the broad word. If the other skill's description is the vague one, that is the one to fix.
- Keep it short. Every turn reads every description.

Use a new `--out` folder for each candidate. Stop after 5 rounds, or when the tuning requests pass. Keep the candidate with the best held-out score, the earlier one on a tie, and show the person before and after with both scores.
