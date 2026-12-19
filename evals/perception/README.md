# With and without Video Perception

This evaluation asks one question: does the same agent, on the same machine,
answer everyday video questions better after Video Perception is installed?

Each task is something a person would actually type, such as "when do I first
mention the Lumina Pro plan?" or "does this have any black screens?". Prompts
never mention FFmpeg, frame sampling, transcripts, or any other method. The
agent has to know what to do.

## What stays the same, what changes

Both conditions run on one machine with the same tools on `PATH`: FFmpeg,
ImageMagick, and whisper.cpp with a local model. Each run starts in an empty
folder that holds only the task's video, and every agent runs headless with the
user's own configuration removed.

| Condition | Video Perception skill | Video Perception MCP server | `video-perception` binary |
|---|---|---|---|
| baseline | no | no | not on `PATH` |
| plugin | yes | yes | on `PATH` |

Isolation per agent, checked with `run.py --probe`:

- **Claude Code** loads project settings only, uses strict MCP, excludes every
  `CLAUDE.md`, and disables memory. The plugin condition adds `--plugin-dir`.
- **Codex** runs with a temporary `HOME` and `CODEX_HOME` that hold only the
  login, so user-level skills do not load. Account-level apps are turned off
  with `apps = false`, because an app can upload the video to a remote service
  and answer from there. The plugin condition adds the skills and the MCP
  server to that temporary home.
- **DeepSeek Harness** runs with a temporary `HOME` and `DSH_HOME`, so
  user-level skills do not load. The plugin condition installs the adapter in
  `integrations/deepseek-harness`.
- **Gemini CLI** runs with a temporary `HOME` whose `.gemini/settings.json`
  selects API-key auth, so the user's settings, `GEMINI.md`, skills, and
  extensions do not load. Tools run in `yolo` approval mode, the headless
  equivalent of the other agents' shell access. The plugin condition copies the
  skills and packs into `.gemini/` and adds the MCP server to the settings.
  Gemini can read a video file as media with `read_file`; the per-run log
  records those reads, so a baseline that watched the video directly is
  visible.

## Fixtures and ground truth

`fixtures.py` builds two videos from a script, so every event happens at a
known time and nothing is downloaded or committed:

- `tutorial.mp4`, 92 seconds: slides and moving footage, narration, an
  on-screen discount code, a long pause, a black gap, and a loud beep.
- `lecture.mp4`, 12 minutes: 18 slides with continuous narration, one spoken
  password, and a room number that is on screen for four seconds.
- `detail.mp4`, 60 seconds at 1080p: a textured close-up with a small serial
  number on screen for six seconds and a small red dot visible for three
  seconds. Both are easy at full resolution and hard in a downscaled frame or a
  contact sheet, so this video shows whether an agent moves to a larger frame
  or a crop, and whether it measures a disappearance instead of assuming it.

The script writes `ground-truth.json` next to the videos. Its timings were
checked against FFmpeg's `blackdetect`, `silencedetect`, and `volumedetect`,
not against Video Perception.

## Tasks

| Task | What the person wants | Passes when |
|---|---|---|
| `tutorial-mention` | Jump to where a product is mentioned | time inside the sentence, 2 s early or 1 s late allowed |
| `tutorial-dead-air` | Cut the long pause | start and end within 1.5 s |
| `tutorial-code` | Read a code shown on screen | exact code, start within 2 s |
| `tutorial-black` | Find blank screens before upload | the one black gap, ends within 1 s, nothing extra |
| `tutorial-spike` | Catch a sound that hurts | time within 1 s |
| `tutorial-cuts` | Count hard cuts | within 1 of the true count |
| `lecture-password` | Find one sentence in 12 minutes | right words, time inside the sentence, 3 s early or 1 s late allowed |
| `lecture-room` | Catch 4 s of text in 12 minutes | right room, start within 3 s |
| `detail-serial` | Read small text in a busy close-up | exact serial, start within 2 s |
| `detail-dot` | Catch something that appears and disappears | appear and disappear times within 1 s |

## Run it

The agents run headless with shell access, so they can run any command your
account can. Run the evaluation in a virtual machine or a throwaway user
account. The shell is not narrowed to a few tools on purpose: the baseline is
meant to show what an agent does on its own, including installing or
downloading things. Each run gets only the environment variables listed in
`ENV_KEEP` in `run.py`.

macOS is required for the fixtures because narration uses `say`.

```sh
python3 evals/perception/fixtures.py
export WHISPER_CPP_BIN="$(command -v whisper-cli)"
export WHISPER_CPP_MODEL="$HOME/.local/share/whisper/ggml-base.bin"

python3 evals/perception/run.py --agent claude --probe
python3 evals/perception/run.py --agent claude --model sonnet --repeat 2 --parallel 4
python3 evals/perception/run.py --agent codex --repeat 2 --parallel 4
DEEPSEEK_API_KEY=... python3 evals/perception/run.py --agent dsh --repeat 2
GEMINI_API_KEY=... python3 evals/perception/run.py --agent gemini --model <model> --repeat 2 --parallel 4

python3 evals/perception/grade.py evals/perception/results/raw/*.jsonl \
  --out evals/perception/results/summary.md --graded evals/perception/results/graded.jsonl
```

To send Gemini requests through a compatible gateway that supplies the key,
set `GOOGLE_GEMINI_BASE_URL` to its Gemini API base URL; `GEMINI_API_KEY` must
still be set, to any value.

`run.py` writes one JSON line per run to `results/raw/`. `grade.py` reads the
final `ANSWER:` line of each run, grades it against the ground truth, and
writes the summary, with the median cost or input tokens each agent reports,
plus a per-run file with each answer, the reason it passed
or failed, and the shell commands the agent ran. Local paths are replaced with
`~` and `<tmp>` before anything is written.

## Results, October 2026

These runs predate the `detail-*` tasks and the cost columns; the next round
adds both.

Runs: Claude Code with Sonnet and with Haiku, Codex with its default model, and
DeepSeek Harness with its default `deepseek-flash` model, 16 runs per condition
each. Baseline runs are from October 18 to 22. Plugin runs are from October 24
and use the capability-contract plugin (decision 0005): a thin Skill, an index
of the machine's capabilities, and the scene detection fix. The baseline did
not change between the two dates, so it was not rerun. The full table is in
[`results/summary.md`](results/summary.md), and every run's answer, grade and
shell commands are in [`results/graded.jsonl`](results/graded.jsonl).

| Agent | Right answers, without and with | Spoken or long-video questions, median time | Quick checks, median time |
|---|---|---|---|
| Claude Code, Sonnet | 16/16 and 16/16 | 109 s and 22 s | 15 s and 27 s |
| Claude Code, Haiku | 16/16 and 16/16 | 412 s and 23 s | 23 s and 23 s |
| Codex | 14/16 and 16/16 | 164 s and 78 s | 32 s and 39 s |
| DeepSeek Harness, Flash | 15/16 and 16/16 | 503 s and 215 s | 132 s and 74 s |

What we learned:

- With the plugin every agent answered every question. Without it Codex
  guessed two spoken answers from the slides, and one DeepSeek run hit the
  15-minute limit with no answer.
- Spoken and long-video questions got 2 to 18 times faster. Without the plugin
  the agents spent 35 to 47 percent of their commands on these questions
  finding out what was installed; the capability index answers that at once.
- Quick checks such as black frames or a loud spike cost Haiku nothing, got
  faster for DeepSeek Harness, and still cost Sonnet and Codex 7 to 12
  seconds.
- An earlier plugin version, a procedure the agent had to follow, made counting
  cuts worse and slowed quick checks more. That is why the plugin became a
  capability contract.

Known measurement noise:

- In earlier runs some agents searched the whole disk for the video's path, and
  Claude Code's headless mode waited for that search before exiting. The plugin
  now says relative paths work; no plugin run in the final round took longer
  than 179 seconds. Four baseline runs, three Haiku and one Sonnet, still
  show the delay.
- The first Codex baseline had account-level apps enabled. In three runs Codex
  uploaded the video to a remote video service and answered from there. Those
  runs were discarded and the Codex baseline was repeated with `apps = false`.

DeepSeek Harness prints only its final answer in headless mode, so the
summary's "Used Video Perception" column reads 0 for it even in the plugin
condition. Claude Code used the plugin in about half of its runs because the
Skill tells it to run quick checks with FFmpeg directly.

## Results, Gemini CLI, December 2026

Gemini CLI 0.32.1 with `gemini-helium`, 10 tasks including the two `detail-*`
tasks, 2 runs per task and condition, December 19. Requests went through a
gateway that supplies the key.

| Condition | Right answers | Median time | Median input tokens | Used Video Perception |
|---|---|---|---|---|
| baseline | 20/20 | 64 s | 169,914 | 0/20 |
| plugin | 20/20 | 52 s | 166,290 | 19/20 |

- Both conditions answered every question, so these tasks cannot show an
  accuracy difference for this model.
- Without the plugin, Gemini extracted frames, crops and audio with FFmpeg and
  read them itself: 81 images and 28 audio clips over 20 runs. It never sent
  the video file to the model.
- With the plugin, 18 runs called `sample`, `observe` or `query`; one more
  called only `capabilities`, and one used no plugin tool. The `detail-*`
  runs used `sample` and then cropped with FFmpeg. Over 20 runs it read 14
  images directly.
- Median time fell by 12 seconds. Median input tokens stayed about the same.
  Input tokens are summed over turns, and a median of 78% of them were cached.
- Per-task medians come from 2 runs each and swing both ways; do not read them
  as per-task findings.
- These runs are not yet in `results/graded.jsonl` or the landing page.
