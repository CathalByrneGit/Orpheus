# Does the wiki help? `orpheus eval`

The same questions, asked with and without the wiki, and a count of which side
put the answer in front of a model. Run it on your own store with questions you
wrote:

```bash
orpheus --db data/orpheus.sqlite eval --questions questions.json
orpheus eval --demo            # five invented documents, throwaway store
```

## What it measures, and what it does not

For each question it builds the context an agent would be handed, under one
character budget (`--budget`, default 1200), and checks whether the expected
strings are in it. It does **not** call a model. A model cannot answer from a fact
that was never retrieved, so this is the part the wiki can be held responsible for;
how well a model uses the context is a different experiment and needs an answerer.

That is also why a question with no answer in the corpus is refused: from the
retrieved text alone, "correctly found nothing" cannot be told from "failed to find
it", and scoring it would reward whichever arm retrieved the least.

- **without**: passages of every document the reader may see, ranked by how many of
  the question's words they hold, quoted until the budget is spent.
- **with**: pages named in the question (ranked by [authority](authority.md)), each
  rendered with its properties, the documents behind each value, whether anyone has
  checked it, and any standing conflict.

Three numbers: **recall** (all expected strings present), **flags** (where a
question expects "disputed" or "unconfirmed", does the context say so; plain text
has no review state, so it scores 0 by construction) and **chars** used.

## Question file

```json
{"name": "My corpus", "questions": [
  {"id": "q1", "kind": "lookup", "question": "Who is the supplier on HSE/2023/0117?",
   "gold": ["Ardmore Digital"], "match": "all", "expect_flag": "disputed"}
]}
```

`gold` is required and matched as whole words, ignoring case and thousands commas.
`match` is `all` (default) or `any`. `expect_flag` is `disputed` or `unconfirmed`.
`--actor-id` measures what that person's agent would get: visibility applies to
both arms.

## The demo, honestly

Five invented documents, written to include an alias, a conflict (a value an
amendment changed), a lookup spread over two documents and an unreviewed page.
The extraction is recorded, so the demo needs no model and is identical every run.
On it the wiki is ahead on cross-document and conflict questions and on flags, and
**behind on one**: q8 asks who the buyer is, which needs a relation the demo does
not extract, and plain text finds it. The tests keep that loss in on purpose.

It shows the harness works. It says nothing about a real corpus, and questions
written by the people who built the corpus favour whoever knows the corpus.
