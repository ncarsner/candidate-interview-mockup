# Question bank format

You can create and edit single questions in the browser (**Admin → Questions → New question**). The editor uses these same rules. For bulk changes, banks are JSON files that you import from **Admin → Questions → Import**, or with `flask import-questions path/to/bank.json`. Questions are matched by `id`, so re-importing a bank updates the existing questions in place. The import upserts and never deletes. Retire a question from the UI instead.

> **Keep real banks out of this public repository.** Both answer keys and prompts are sensitive: a published prompt can be researched, or given to an AI assistant, before the exam. Keep the working bank at `private/question_bank.json`. `.gitignore` ignores `private/`, `*.bank.json` and everything in `data/` except the demonstration sample, and the `forbid-question-banks` pre-commit hook blocks those paths even with `git add -f`. Back up the real bank in a private repository or a secrets manager. Treat any question that has ever been public, including in git history, as exposed and retire it.

The examples below are placeholders that illustrate the format only; never base documentation examples on real bank questions. `data/sample_questions.json` shows every question type. Its questions are tagged only with `sample-analyst` and `sample-developer`, so importing it alongside a real bank never adds them to a real role's pool.

```json
{
  "areas": [
    {"slug": "sql", "name": "SQL"}
  ],
  "roles": [
    {"slug": "data-analyst", "name": "Data Analyst", "description": "optional"}
  ],
  "questions": [ ... ]
}
```

`areas` and `roles` are optional if they already exist. Questions reference both by `slug`. Areas are the managed assessment areas that exam blueprints allocate questions from; they can also be created and renamed under **Admin → Areas**. An import that references an area slug that is neither declared in the bank nor already stored is rejected as a whole, so a typo can't create a stray area. Declaring an existing slug with a new name renames the area.

## Common fields

| field | required | notes |
|---|---|---|
| `id` | yes | Stable unique id, `A-Za-z0-9_.-`, ≤ 64 chars |
| `kind` | yes | `multiple_choice`, `matching`, or `short_answer` |
| `prompt` | yes | Plain text. Newlines are preserved and HTML is escaped. |
| `roles` | yes | List of role slugs |
| `area` | yes | Area slug (see above) |
| `control` | no | `attention`, `anchor` or `ai_check` (see Control questions) |
| `level` | no | e.g. `Entry-Level`, `Junior`, `Senior` (default `Any`) |
| `points` | no | Default 1 |
| `time_limit_seconds` | no | 10–7200. Overrides the exam's per-question default |

## Multiple choice

```json
{"id": "example-mc-001", "kind": "multiple_choice", "roles": ["data-analyst"],
 "prompt": "Example prompt: which of these is a primary color?",
 "options": ["Green", "Blue", "Orange"],
 "correct": [1],
 "multiple": false}
```

`correct` holds zero-based indexes. Set `"multiple": true` (or list more than one index) for select-all-that-apply questions, which are all-or-nothing. Options are shuffled for each candidate.

## Matching

```json
{"id": "example-match-001", "kind": "matching", "roles": ["data-analyst"], "points": 2,
 "prompt": "Example prompt: match each animal to its sound.",
 "pairs": [["Cow", "Moo"], ["Cat", "Meow"]],
 "distractors": ["Quack"]}
```

Candidates choose a right-hand item for each left-hand item. Both columns are shuffled. `distractors` are extra right-hand items that match nothing. Scoring is proportional to the number of correct pairs.

## Short answer

```json
{"id": "example-short-001", "kind": "short_answer", "roles": ["data-analyst"], "points": 5,
 "prompt": "Example prompt: describe the water cycle in three sentences.",
 "max_length": 1000,
 "rubric": "5: evaporation, condensation and precipitation, each explained correctly. 0: incorrect."}
```

Short answers are graded by a reviewer, who sees the `rubric`. Candidates never see it.

## Images

The prompt, each multiple-choice option and each left-hand matching item can show an image. Right-hand matching items stay text, because they render in a drop-down that can't show images.

```json
{"id": "example-img-001", "kind": "multiple_choice", "roles": ["data-analyst"],
 "prompt": "Example prompt: which shape is shown?",
 "image": {"path": "images/example-1.png", "alt": "A flat shape outlined in black"},
 "options": [
   {"text": "Option A", "image": {"path": "images/example-2.png", "alt": "A small blue shape"}},
   "Option B"
 ],
 "correct": [0]}
```

A matching left item uses the same object form, for example `"pairs": [[{"text": "Item 1", "image": {...}}, "Answer"], ...]`.

- **Paths** are relative to the bank file and must stay inside its directory, so a bank and its images live together in `private/`. Images are read only by `flask import-questions`. The browser import accepts banks without image paths; attach images to individual questions in the editor instead.
- **Alt text** is required. Describe what is shown without giving away the answer.
- **Formats:** PNG, JPEG and WebP, identified by their content, not the file extension. SVG is rejected. The limits are `IMAGE_MAX_BYTES` per image (default 1 MiB) and `IMAGE_MAX_QUESTION_BYTES` per question (default 4 MiB).
- **Confidentiality:** images are as sensitive as prompts. They are stored in the database under a hash of their content, the original file name is discarded, and descriptive metadata (PNG text chunks, JPEG EXIF, XMP and comments, WebP EXIF and XMP) is removed. Candidates receive images only through a link that is unique to their attempt and works only while the question is on screen. Never put question images under `app/static/`, which is public.
- **Accessibility:** images scale to the screen width. For a question that depends on fine visual detail, record a text alternative in the rubric or reviewer notes for candidates who need an accommodation.

## Control questions

A question can be marked as a control with `"control"`. Controls render exactly like other questions, so candidates can't tell them apart.

| `control` | Kinds | Scored | Reported to reviewers as |
|---|---|---|---|
| `attention` | multiple choice, matching | no | passed or failed (a flag when failed or unanswered) |
| `anchor` | any | yes | its score, also totaled separately as the anchor score |
| `ai_check` | multiple choice, short answer | no | a flag when the answer shows a configured signal |

An AI-assistance check also needs `ai_signal`: the zero-based indexes of options whose choice suggests AI assistance, or phrases whose presence in a short answer does (case-insensitive).

```json
{"id": "example-ctl-001", "kind": "multiple_choice", "roles": ["data-analyst"],
 "control": "ai_check",
 "prompt": "Example prompt only.",
 "options": ["Option A", "Option B", "Option C"],
 "correct": [0],
 "ai_signal": {"options": [2]}}
```

Control questions are drawn only into control slots, never into ordinary blueprint allocations. An exam's blueprint sets how many attention and AI-assistance checks it gets (one per N questions, at least one), which calibration anchors every candidate receives, and the earliest position for any control, which can't be lower than 5. Controls count toward the exam's question total and time limit.

> **Keep controls private.** Which questions are controls, and their signals, are as sensitive as answer keys. Keep them in private banks only, rotate them regularly, and retire any that are exposed. Results are advisory and never reject a candidate on their own. Attention checks must be unambiguous for every candidate, including candidates who use assistive technology. AI-assistance checks must not rely on text that is visually hidden but read by screen readers, or on any other technique that disadvantages them.

## Editing questions that are already in use

Each attempt stores a frozen copy of every question it drew. Editing a question, whether in the browser or by re-importing, only affects attempts that start afterwards. Past attempts keep the exact prompt, options, answer key and points the candidate was given.
