# Orpheus

Document facts with provenance and human review. A stdlib-only core in
`orpheus/`, served by Datasette through `plugins/` and `templates/`.

## Commands

```bash
pip install -e '.[dev]'
python3 -m pytest                 # ~1 minute, no network or API keys
tests/e2e/browser_loop.sh         # real Datasette over HTTP; run after touching plugins/ or templates/
orpheus --db data/orpheus.sqlite serve
```

## Rules that are easy to break

- All writes go through `orpheus.api.handle()`. No SQL in `plugins/`.
- Core has no third-party imports. New dependencies are optional extras.
- Review never deletes: corrections and rejections go through `orpheus/review.py`
  so they land in `edit_history`.
- What a reviewer typed is what gets stored, including a cleared field
  (`tests/test_review_forms.py`).
- Permissions are decided in `orpheus/auth.py` / `api.py`. Templates only decide what to draw.
- Never serve a live store with `--immutable`.

## UI

- Every page extends `templates/orpheus_base.html`. Styles go in
  `templates/orpheus_style.css`, not inline.
- Keep screens terse: say what the state is and what to do. Explanation goes
  behind `<details class="why">`, or nowhere. Don't add design rationale to the UI.
- Serif is for text quoted from a document. Yellow highlight means evidence.
- Check UI changes in a browser. Grepping the HTML is not enough.

## Docs

- `README.md`, `docs/user-guide.md` and `docs/developer-guide.md` are the docs;
  keep them short. Longer write-ups go in `docs/notes/`.
