---
description: Get to the real decision with a short interview, then create a 1-Click Decision card in Bridge; or list, show and score cards
argument-hint: "[list | show <id> | <brain dump of the decision you need to make or hand off>]"
---

Work with 1-Click Decision cards in Bridge (`https://bridge.xray.tech`) using `bridge decide` (or the MCP tool `bridge_decide`).

## List or inspect

- No arguments, or `list`: run `bridge decide list` and show open decisions with their weighted option rankings.
- `show <id>`: run `bridge decide show <id>`.
- If the current branch's bound task is blocked by an open decision (`bridge decide check` exits 2), pause changes to that task and give the user the card's ID and link.

## Make a new decision: interview first, then create

Anything else in the arguments is a brain dump of a decision the user needs to make, or wants to hand to someone on the team. Don't send them to the Bridge form. Get to the core of the decision here, in the conversation, and then create the card.

1. **Read the brain dump.** Note what it already answers. Run `bridge context` (or `bridge_context_pull`) once for related tasks, open decisions and team names, and skip anything that answers. If a decided card already covers the question, say so and stop.
2. **Interview, one question at a time.** Wait for each answer. Ask at most five questions, skip what is already known, and keep each to one short sentence. When there is a closed set of answers, offer choices (in Claude Code, `AskUserQuestion`).
   1. **Goal:** what outcome do they actually want? What would "this went well" look like in three months? If the first answer is a solution in disguise ("we need Kafka"), ask what it is for.
   2. **Why now:** what is blocked, by when, and what does waiting cost? Is it cheap to undo? If it is, say so and suggest they just decide, or file an **advisory** card instead of a blocking one.
   3. **Options:** what is on the table, and what was ruled out and why? Add any real option they missed, including doing nothing.
   4. **What matters:** the two or three criteria the choice should be judged on, most important first. These become weights from 1 to 10.
   5. **Who decides:** the user, or a teammate they hand it to? Who should weigh in, and who only needs to be told?
3. **Say it back.** Give one sentence, "The real question is …", followed by the card you would create: title, context, 2–4 options with exactly one recommended, criteria, decider and recipients, urgency, and blocking or advisory. Wait for their OK and make any change they ask for.
4. **Create it** with `bridge decide propose` and the flags `--title`, `--context`, `--to`, `--mode`, `--options`, `--criteria`, `--urgency`, plus `--confidence`, `--confidence-reason` and `--caveat` where the interview gave them. Then send the card's link (`decisionUrl`).

In an unattended run (AFK, no one to answer), skip the interview. Propose an **advisory** card (`--mode advisory`, Default-Unless-Vetoed) from what the context gives, and list the questions you would have asked in `--additional-info`.
