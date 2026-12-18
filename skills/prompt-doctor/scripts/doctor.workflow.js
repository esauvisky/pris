export const meta = {
  name: 'prompt-doctor',
  description: 'Audit Pris prompts, brain files and skills; verify every finding before reporting',
  phases: [
    { title: 'Review', detail: 'one reviewer per skill plus cross-cutting reviewers' },
    { title: 'Verify', detail: 'an independent skeptic per finding' },
  ],
}

// args: the JSON printed by static_checks.py (findings, skills, brain, src, db, leak_terms, budget).
const S = args
const BRAIN = S.brain
const SRC = S.src

const FINDINGS = {
  type: 'object',
  properties: {
    findings: {
      type: 'array',
      items: {
        type: 'object',
        properties: {
          check: { type: 'integer' },
          severity: { type: 'string', enum: ['error', 'warn', 'info'] },
          file: { type: 'string' },
          line: { type: 'integer' },
          title: { type: 'string' },
          detail: { type: 'string' },
          evidence: { type: 'string' },
          suggestion: { type: 'string' },
        },
        required: ['check', 'severity', 'file', 'line', 'title', 'detail', 'evidence', 'suggestion'],
      },
    },
  },
  required: ['findings'],
}

const VERDICT = {
  type: 'object',
  properties: {
    real: { type: 'boolean' },
    severity: { type: 'string', enum: ['error', 'warn', 'info'] },
    reason: { type: 'string' },
  },
  required: ['real', 'severity', 'reason'],
}

const CHECKS = `Checks (numbered as in the report):
5 references to devices or external ids that the deployment's own tools say do not exist (use a Home Assistant tool only if one is in your tool list)
6 a skill in the wrong category: brain/skills/actions/ holds skills whose end product is something Pris does (a file, a filled form, a purchase, a device change, a script run); brain/skills/knowledge/ holds skills where Pris answers or advises and the person acts
11 contradictions between layers (SOUL, IDENTITY, MEMORY, user profiles, prompts, skills)
12 the same fact or rule in more than one place; name the canonical home
13 misplaced information: a person's facts outside users/<name>.md, Pris procedures in MEMORY, household facts inside a skill, topic knowledge in an always-loaded file
14 stale, time-bound information: past dates, finished tasks, "currently", old addresses, versions or prices
15 exaggerated or unverifiable claims: absolutes, invented numbers, overconfident technical statements
16 facts that can be checked on this host and are false: run read-only commands (ls, test -e, --help, systemctl status, ss) to confirm; never change anything
17 weak instructions: vague, no trigger, conflicting priorities, "do X unless..." exceptions, prohibitions that would work better as a recipe
18 skill triggering: descriptions that overlap another skill's, describe the steps instead of when to use the skill, or skills unused for a long time (usage below)
19 translation damage: inverted negations, mistranslated slang or terms, literal pt-BR payloads (messages to send, UI labels, templates) that were translated
20 fragile authorization: authority granted on a spoofable signal (a phrase, a name in text), limits that conflict
21 instructions that tell the agent to fall back silently, swallow an error, or try something else when the first way should work
22 tone and persona rules that contradict each other between voice, SOUL and per-person rules
Report only real problems with exact file (repo-relative: brain/... or src/...) and 1-indexed line, quote the evidence, and give a concrete suggestion. Do not edit any file. An empty list is a fine answer.`

const RULES = `Roots: brain = ${BRAIN}, shipped source = ${SRC}, database = ${S.db} (open read-only: sqlite3 "file:${S.db}?mode=ro").`

const cross = [
  {
    key: 'layers',
    prompt: `Read every always-loaded file: ${BRAIN}/SOUL.md, IDENTITY.md, MEMORY.md, ${BRAIN}/users/*.md, the effective prompts (a file in ${BRAIN}/prompts/ replaces ${SRC}/prompts/ of the same name; <name>.extra.md in ${BRAIN}/prompts/ is appended to it, and so is the output of <name>.extra.sh, run on every load) harness, voice, cron, non-admin, worker with their extras, and the SKILL.md frontmatter and first section of every skill listed below. Apply checks 11, 12, 13, 20 and 22 across them.`,
  },
  {
    key: 'triggering',
    prompt: `Read the frontmatter description of every skill listed below and the first screen of each SKILL.md. Skill usage: run sqlite3 on the database: SELECT json_extract(tool_input,'$.skill') s, COUNT(*), MAX(ts) FROM audit WHERE tool_name='Skill' GROUP BY s. Apply checks 6 and 18.`,
  },
  {
    key: 'reflection',
    prompt: `Check 23: review what changed in the brain in the last 7 days: \`git -C ${BRAIN} log --since=7.days -p\` and the uncommitted \`git -C ${BRAIN} diff HEAD\` plus untracked files (\`git -C ${BRAIN} status --short\`). Report additions that are noise, duplicates of existing facts, wrong, or misplaced. Use check number 23 for these.`,
  },
  {
    key: 'promotion',
    prompt: `Check 24: find brain content worth shipping to EVERY Pris installation (into ${SRC}/prompts or a shipped skill in ${SRC}/skills). Look at ${BRAIN}/prompts/*.md (especially files that replace a shipped prompt), the skills listed below, and lines in SOUL.md and MEMORY.md about how Pris, its harness, tools or channels behave. A candidate must pass ALL of: (1) generic, no household names, places, devices, accounts or habits, explicit or implied; (2) about Pris itself, not general world knowledge; (3) useful to most installations; (4) not a household preference or style choice unless clearly the better default for everyone; (5) needs only what ships with Pris (no brain-side scripts or integrations, no host paths, no local services); (6) proven across several conversations or fixing a failure seen more than once; (7) worth its token cost for every installation and not contradicting or duplicating a rule already in ${SRC}. Report only Ship (passes all: give the target file in src and the exact text) or Split (the generic core ships, the household part stays in a brain slot such as harness-context.md or voice-context.md: give both halves). Put the verdict and the target in the title. When in doubt, do not report it.`,
  },
  {
    key: 'leaks',
    prompt: `Check 25: read ${SRC}/prompts/*.md, ${SRC}/skills/**, ${SRC}/AGENTS.md, ${SRC}/config.example.json and ${SRC}/templates/*. Report household details that leaked into shipped source: names, places, devices, accounts, local hosts or paths, household habits written as general rules, pt-BR phrases from this household. Terms found in the brain that must not appear in src: ${JSON.stringify(S.leak_terms)}.`,
  },
  {
    key: 'static',
    prompt: `Triage these mechanical findings from static_checks.py. For each, open the file and decide whether it is a real problem (a broken reference, a stale path on this host, a real secret or personal data, Portuguese prose where SOUL wants English prompts, and so on) or a false positive (a path that lives on another device or inside a container, a URL path, a literal payload). Report only the real ones, merged per file where several hits share one cause, keeping the check number. Token budget (estimates, last run first): ${JSON.stringify(S.budget)}. Findings: ${JSON.stringify(S.findings)}`,
  },
]

const perSkill = S.skills.map((s) => ({
  key: `skill:${s.name}`,
  prompt: `Review the skill \`${s.name}\` (${s.shipped ? 'shipped, in src' : 'brain'}): every file in ${s.dir}. Apply checks 13, 14, 15, 16, 17, 19, 20 and 21 to it. Compare against MEMORY.md and SOUL.md in ${BRAIN} only where a fact overlaps.`,
}))

const skillList = S.skills.map((s) => `${s.name} (${s.dir})`).join('\n')

const results = await pipeline(
  [...cross, ...perSkill],
  (job) =>
    agent(`${job.prompt}\n\nSkills:\n${skillList}\n\n${RULES}\n\n${CHECKS}`, {
      label: `review:${job.key}`,
      phase: 'Review',
      schema: FINDINGS,
    }),
  (res, job) => {
    if (res === null) return { job: job.key, failed: true, findings: [] }
    return parallel(
      res.findings.map((f, i) => () =>
        agent(
          `Try to REFUTE this finding of a prompt audit. ${RULES}

Finding (check ${f.check}, ${f.severity}) in ${f.file}:${f.line}
Title: ${f.title}
Detail: ${f.detail}
Evidence: ${f.evidence}
Suggestion: ${f.suggestion}

Open the file and everything the finding depends on. It is real only if the quoted evidence is in the file as claimed and the problem holds after reading the surrounding context and the other layers it touches. For check 24, argue that the content should NOT ship to every installation, against the seven criteria in its title and detail; it survives only if your best argument fails. For check 16, rerun the read-only command yourself. Default to real=false when uncertain. Do not edit any file.`,
          { label: `verify:${job.key}#${i + 1}`, phase: 'Verify', schema: VERDICT },
        ).then((v) => (v === null ? { ...f, unverified: true } : v.real ? { ...f, severity: v.severity, verdict: v.reason } : null)),
      ),
    ).then((verified) => ({ job: job.key, failed: false, findings: verified.filter(Boolean) }))
  },
)

const failed = results.filter((r) => r.failed).map((r) => r.job)
if (failed.length) log(`reviewers that returned nothing: ${failed.join(', ')}`)
return { failed, findings: results.flatMap((r) => r.findings) }
