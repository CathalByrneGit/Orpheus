← [Back to index](index.md)

# Insights

`/-/orpheus/insights` answers "where do I look first". `quality.py` measures
extraction and `lint.py` finds defects; this reads the wiki itself.

- **Pages** are counted by what has been decided: confirmed or amended against
  waiting. Rejected and merged pages are not counted. `oldest_waiting_days` is
  the age of the oldest page nobody has decided on.
- **Per domain:** pages, share confirmed, waiting, oldest, curators. Pages with
  no domain get their own row. A domain that has pages and no curator is called
  out, because nobody has been asked to decide on them.
- **Documents:** how many the reader can see, and how many have had nothing
  extracted.
- **Everything is over what the reader may see**, by the same rule as the wiki.
  A total that included a page they cannot open would say that it exists.

## Searches that found nothing

The search page reports an empty result with `POST /search/miss`, which runs the
search again for that person and records it only if it really was empty. A GET
never writes, and Datasette serves GETs on a connection that cannot.

- One row per query (case and spacing folded), with a count and first and last
  seen. Queries shorter than 3 characters are ignored, long ones are cut at 200
  and the table keeps at most 5,000 rows.
- **No person is recorded.** What people type is sensitive, so only
  administrators see it and nothing says who typed it.
- It is telemetry and is not in `edit_history`.
- A miss is relative to the reader: a search can find nothing for someone who is
  not allowed to see the page that exists.

An administrator can turn a miss into a task: see [Gaps](gaps.md).
