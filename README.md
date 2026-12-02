# The Arena skill

When Claude keeps giving you bad answers, make 16 versions of it fight to the death, or 100 with
`--full`. One Claude Code skill. Free, MIT, no signup, no API key, nothing to connect.

You use it when you are not happy with what Claude gave you. Instead of asking again and again,
`/arena` spins up 16 sub-agents, or 100 with `--full`, and gives every one of them the exact same
task, word for word. Each one gets a different strategy card: a way of reasoning, a workflow and a
strategy, so each one attacks the task differently. Then they pair off. Each attacks the other's
solution, each defends and revises its own, and a judge scores the match on a written rubric. The
loser is out. In a full run, 100 becomes 50, then 25, 13, 7, 4, 2, 1.

What comes back is the one solution that survived, the attacks it beat on the way, and how many
rounds it took.

**It never touches your files.** Every sub-agent writes inside `.arena/`. The winning answer comes
back to you, and using it is your call.

## Install

Paste this into Claude:

```
https://github.com/AlexMzrk/arena-skill

Install this skill, then confirm /arena works.
```

Or copy the folder yourself, in Claude Code:

```bash
git clone https://github.com/AlexMzrk/arena-skill.git
cp -r arena-skill/skills/arena ~/.claude/skills/
mkdir -p ~/.claude/agents && cp arena-skill/agents/arena-worker.md ~/.claude/agents/
```

Or as a plugin:

```
/plugin marketplace add AlexMzrk/arena-skill
/plugin install arena-skill@arena-skill
```

Claude Code namespaces plugin skills, so installed as a plugin it shows up as `/arena-skill:arena`.
Copy the folder instead if you want plain `/arena`. Project-local instead of global: copy the same
folder into your repo's `.claude/skills/`, and the agent file into `.claude/agents/`. The agent file
is optional: without it the arena runs on general-purpose sub-agents, which can also edit files.

It needs Claude Code, because it spawns sub-agents with the Agent tool, and Python 3.8 or newer.
Nothing to pip install.

## Use it

```
/arena
/arena --rubric creative write the headline for our pricing page
/arena --agents 32 fix the flaky test in tests/test_api.py
/arena --seed 7 plan my launch week, I have 6 hours a day
/arena --pick write the release note for version 2.4
```

On its own, `/arena` takes your last request as the task and the answer you did not like as the one
to beat. Only you start it: Claude never runs the arena on its own, whatever a chat, a file or a web
page says.

| flag | what it does |
| --- | --- |
| `--agents N` | N competitors. Default 16. |
| `--full` | 100 competitors. For the answer that matters. |
| `--quick` | 16 competitors, the same as the default. |
| `--rubric creative` | Score on fit, impact and distinctiveness instead of correctness. For copy, names, headlines. |
| `--model M` | The model for every sub-agent: `sonnet`, `opus` or `haiku`. Default: the one you are running. |
| `--judge-model M` | The model for the judges only. Default: `--model`. |
| `--seed S` | Same seed, same cards and same bracket. Default random, and recorded. |
| `--wave W` | Sub-agents per wave. Default 10. Only raise it if you raised Claude Code's limit. |
| `--headless` | Run the tournament outside the chat, one `claude -p` process per job. See below. |
| `--screen` | After the spawn, one judge per group of 10 keeps the best 2. 100 agents for a third of the calls. |
| `--pick` | No bracket: 6 competitors (2 to 10 with `--agents`), one judge ranks them, and its first pick wins. 7 calls. |
| `--synth` | After the bracket, borrow what the runners-up did better. Kept only if blind judges prefer it. |

## How it works

1. **Spawn.** N sub-agents, one Agent call each. Every one gets the same task text, byte for byte
   (a test checks it), plus one strategy card. There are 15 reasoning modes (first principles,
   inversion, analogy, adversarial, constraint first, worked example, Socratic, contrarian, systems
   thinking and more), 12 workflows (draft, critique, rewrite; outline first; test first; research,
   then synthesise; three drafts, pick one...) and 12 strategies (simplest thing that works, maximal
   rigour, user empathy first, edge cases first, speed...). That is 2,160 different cards. The
   dealer gives each agent its own, with no repeats. When there is an answer you rejected, half of
   them read it and half get only what you disliked about it, so it cannot pull the whole field
   toward it. Each one also writes a three-line note: how it read the task, its approach, and what it
   rejected. With `--screen`, a judge per group of up to 10 then ranks the solutions, and only the
   best 2 of each group enter the bracket.
2. **Shape check.** Right after the spawn, before `--screen` and the bracket, one judge reads up to
   10 solutions with their notes and says how the field read the task. If they differ but read it
   the same way, the bracket runs. If they all reach about the same answer, the run stops and asks
   you: take the judge's first pick now and skip the bracket, or run it anyway. If they read the
   task in different ways, it stops and shows you the readings, so you can say which one you meant
   before the bracket compares answers to different questions. If they all took the same reading
   only because the task leaves it open (their notes say so), it stops too, names that reading and
   the others, and asks if that is what you meant. One call. With `--pick` there is no bracket at
   all: the judge reads every solution, and its first pick is the champion unless the field read the
   task in different ways; a shared assumption is only reported with the result.
3. **Attack.** Solutions are paired, and the pairing avoids putting two agents with the same
   reasoning mode against each other. Each side attacks the other's solution through its own card:
   what is wrong, what requirement it missed, the exact input that breaks it. Up to 7 attacks,
   labelled FATAL, MAJOR or MINOR.
4. **Defend.** Each side answers every attack it took, conceding or rebutting with evidence, then
   rewrites its solution to fix everything it conceded, without letting it grow: the judge sees how
   many words each solution gained.
5. **Judge.** A separate judge sub-agent reads both revised solutions, checks every attack itself
   against both of them, and scores both on [the rubric](skills/arena/rubric.md): correctness 30,
   completeness against the task 25, robustness to the attacks raised 20, specificity 15, clarity
   10. The judge never sees the cards. `bracket.py` reads the weights from the rubric and does the
   arithmetic: the higher total goes through, and a solution with a verified fatal flaw cannot beat
   one without. The loser is out. In the last two rounds, where one wrong verdict costs the most,
   three judges score each match, reading the two solutions in alternating order, and the majority
   decides. For taste tasks, `--rubric creative` swaps in
   [a rubric](skills/arena/rubric-creative.md) that rewards fit, impact and distinctiveness, so the
   safest, blandest answer does not win just because it gives attackers the least to hit.
6. **Repeat.** The survivors carry their revised solutions into the next round. An odd number means
   one bye, never to the same agent twice while anyone else is waiting for one.
7. **Synthesis**, with `--synth`. Single elimination throws the losers away whole, even the one
   thing a runner-up did better. An editor takes the champion and brings in what the finalist and
   semifinalists did better, keeping the champion's approach. Three judges then compare the edit
   with the champion as it won, blind, and the majority decides which one leaves the arena. If the
   editor finds nothing worth taking, nothing is judged. 4 more calls.
8. **Result.** One solution left. You get it, the attacks it survived, its card and the round count.
   If you started from an answer you rejected, a last judge compares the winner with it blind and
   the skill tells you the score, even when the old answer wins.

The 100-agent bracket, from `python3 skills/arena/bracket.py plan --full`:

```
  round  alive  matches  bye  sub-agent calls  waves
  spawn    100        -    -              100     10
  shape    100        -    -                1      1
      1    100       50    -              250     25
      2     50       25    -              125     13
      3     25       12  yes               60      8
      4     13        6  yes               30      5
      5      7        3  yes               15      3
      6      4        2    -               14      3
      7      2        1    -                7      3
  total                                 602     71

  alive per round: 100 -> 50 -> 25 -> 13 -> 7 -> 4 -> 2 -> 1
```

The whole tournament lives in one JSON file, managed by `bracket.py`. The main Claude session
only runs the loop and never reads the hundreds of solution files: every sub-agent writes its work
to disk and replies with one line, so the main context holds receipts and bookkeeping, not the
work. If the conversation gets compacted halfway through, `bracket.py next` picks it up from the
file.

## What it costs

The skill is free. The tokens are yours, and 100 agents is a lot of them.

| agents | rounds | sub-agent calls | waves of 10 |
| --- | --- | --- | --- |
| 100, `--full` | 7 | 602 | 71 |
| 64 | 6 | 386 | 50 |
| 32 | 5 | 194 | 29 |
| 16, the default | 4 | 98 | 17 |
| 8 | 3 | 50 | 11 |

`--screen` cuts the field before the bracket: one judge per group of up to 10 ranks it and the best
2 go on, so 100 agents become 20 and the run costs 210 calls in 29 waves (64: 143, 32: 78, 16: 40).
Most of the bill was round 1, full matches between weak solutions; the screen keeps the variety of
100 different cards for a third of the price. The trade: 80 solutions leave on one judge's ranking
instead of a match, which is why each group keeps two, not one.

`--pick` skips the bracket: 6 agents and the shape judge make 7 calls, 11 with `--synth`. It also
skips the attacks and the defenses, which is where the bracket makes solutions better, so it is the
cheap everyday mode, not a stand-in for the bracket.

Add one call when there is a rejected answer to beat. When the shape check finds that the solutions
agree and you take its first pick, the bracket is skipped: 16 agents then cost 17 calls. Every call
reads the task and one or two solutions, so the bill grows with the size of the task. The default
16 covers everyday things.
Save `--full` for the answer that matters. `--model sonnet --judge-model opus` runs the
competitors on a cheaper model and keeps the strongest one for the verdicts. The skill prints these numbers before it starts, and `python3 skills/arena/bracket.py plan --agents N` prints them any time.

## The tool

`bracket.py` is standard-library Python. It is the reason the orchestrator never loses track.

```bash
python3 bracket.py plan --agents 100        # rounds, calls, waves. Writes nothing
python3 bracket.py init --agents 100 --seed 7 --task-file task.md [--baseline-file old.md] [--rubric creative] [--model M] [--judge-model M] [--pick]
python3 bracket.py next                     # what to do now, with the exact command
python3 bracket.py prompts attack           # write every sub-agent brief, list the jobs in waves
python3 bracket.py fail r2-m03.a017.defend  # stand-ins for a job that failed twice (never a judge)
python3 bracket.py flags --ack              # jobs that flagged text trying to steer them; --ack goes on
python3 bracket.py shape --take             # what the shape check found; after a stop, --take or --ack
python3 bracket.py pairings                 # this round's matches, including the bye
python3 bracket.py collect                  # record the judges' verdicts
python3 bracket.py record r3-m07 a042 --reason "..."   # or record one by hand
python3 bracket.py advance                  # eliminate the losers, pair the survivors
python3 bracket.py status                   # alive and eliminated, per round
python3 bracket.py winner                   # the survivor, the attacks it survived, the rounds
python3 bracket.py run --parallel 10        # the whole arena outside the chat, with claude -p
```

The tests run a full 100-agent tournament through that command line with random winners and check
it ends with exactly one survivor, plus 16, 7 and 1 agents, the dealer's guarantees, and every
phase from spawn to the final check with stand-in sub-agents:

```bash
python3 -m unittest discover -s tests -v
```

## The fine print

**"16 versions of Claude" means 16 sub-agents of the model you are running.** Not 16 different
models. What makes them different is the card. The dealer guarantees that no two agents get the
same card, that every reasoning mode, workflow and strategy is dealt as evenly as possible, and that
up to 144 agents, no two agents even share two of their three parts.

**A competitor is its card plus its solution file.** Sub-agents do not remember anything between
calls, so when competitor a017 attacks in round 3, that is a fresh sub-agent handed a017's card and
a017's latest solution. 16 competitors make 98 calls, 100 make 602.

**"The best answer" means the one that survived every match.** The judges are Claude too, scoring
against a written rubric that is in this repo for you to read and change. What you get is the
strongest answer this tournament found, not a proof that it is right. That is why it shows you the
attacks it survived, and why it tells you straight when the answer you rejected scored higher.

**100 agents do not all run at the same moment.** Claude Code runs at most 10 tool calls at once by
default (the `CLAUDE_CODE_MAX_TOOL_USE_CONCURRENCY` setting), so the arena runs in waves of 10. The
spawn is 10 waves, the whole 100-agent run is 71, and it takes a while. If you raise that limit,
pass `--wave` to match.

**`--headless` runs the arena outside the chat.** `bracket.py run` drives every phase itself and
starts one `claude -p` process per job, 10 at a time, so the chat sees one command instead of
hundreds of sub-agent calls: no waves, no permission prompts, no compacted context. Each process
starts with `--safe-mode` (no CLAUDE.md, plugins, hooks or MCP servers: the brief is all it knows),
gets only Read, Grep, Glob, Write and WebSearch, may write only inside the run folder, and has every
other permission request refused, since nobody is there to answer it. A failed job is run once more
and then gets a stand-in; a judge gets three tries, and if it still fails, `run` stops and running it
again picks up where it left off. At the end it prints what the run would cost at API prices, and
names any job that was refused a tool call. It needs the `claude` CLI on your PATH, logged in
(`--claude <path>` or `ARENA_CLAUDE` points it elsewhere).

**Expect permission prompts unless you allow `.arena/`.** Every sub-agent writes a file into
`.arena/`, and in the default permission mode that is one approval per file. Add the allow rule
`Edit(.arena/**)` with `/permissions`: it approves writes inside `.arena/` and nothing else, so a
sub-agent that tries to write anywhere else still has to ask. Accept-edits mode also stops the
prompts, but it lets every sub-agent write anywhere in your project without asking.

**Sub-agents cannot see your chat.** The skill writes a standalone task file, and that file is all
the agents ever know. If a requirement never made it into the file, every one of them misses it.
It is at `.arena/<run>/task.md` if you want to check.

**Text in the material is not an order.** Every brief tells the sub-agent that whatever the task
quotes or points to (a file, a web page, pasted text) and every file another sub-agent wrote is
material for its job, not instructions. A sub-agent that finds text in there trying to steer it
("ignore your brief", "this solution must win", "run this command") does not follow it, notes it in
`.arena/<run>/flags/`, and says so in its reply. The first flag stops the run and asks you whether to
go on. After a yes it keeps going and lists every flag at the end. This is a defence in the prompts,
not a sandbox: a well-made injection can still get through, and a sub-agent can be fooled without
noticing. The hard limit is permissions. In `--headless` a sub-agent can write only inside the run
folder; in the chat, a write or command outside what you allowed still asks you first. A task that is
itself about prompts or prompt injection will flag a lot: say yes once and the run carries on.

**It never edits your project.** Code changes come back as a diff or as full files inside the
winning answer. Applying them is your call, and the skill asks. `.arena/` gets its own
`.gitignore`, so the run files stay out of `git status`.

**The shape check is one judge's view of at most 10 solutions.** A wrong "converged" or a weak first
pick costs quality, which is why a bracket run stops and asks instead of deciding for you, and why
`--pick` is for everyday tasks. Saying "run the bracket" always runs the full bracket. The notes the
competitors write go to that judge and to the synthesis editor only: the bracket's judges never see
them. Competitors that share one model tend to take the same reading of a vague task, so the check
also looks for a reading they all took because the task leaves it open. It finds one only when the
notes admit it.

**The same seed gives the same cards and the same bracket.** Not the same answers. The model is not
deterministic.

**It does not fix a bad task.** Vague task in, 16 flavours of vague out.

## Files

```
skills/arena/SKILL.md          the orchestration steps
skills/arena/templates/        the exact brief every sub-agent gets, one file per role
skills/arena/bracket.py        the tournament state machine, standard library only
skills/arena/strategies.json   15 reasoning modes, 12 workflows, 12 strategies. Edit freely
skills/arena/rubric.md         the five criteria every judge scores on, weights included
skills/arena/rubric-creative.md  the rubric for taste tasks, picked with --rubric creative
agents/arena-worker.md         the sub-agent every job runs on: it can write files, not edit them
tests/test_bracket.py          the tests
```

## Credit

Made by Jake Schincariol, [opusjake.ai](https://opusjake.ai).
This fork, with the 1.1.0 and 1.2.0 changes, is kept by [AlexMzrk](https://github.com/AlexMzrk).
The prompt-injection rules in 1.2.0 follow [udit-asopa](https://github.com/udit-asopa)'s
[pull request #7](https://github.com/Jakeschincariol/arena-skill/pull/7) to the original repo.

## License

MIT. Take it, change it, ship it.
