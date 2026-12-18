← [Back to index](index.md)

# Gaps

A search that found nothing is a measurement ([Insights](insights.md)). A **gap**
is one of those somebody decided is worth answering.

1. **Track.** An administrator picks a missed search on Insights. One gap per
   query; it leaves the untracked list.
2. **Route.** Give it a domain. An unrouted gap is seen by administrators only.
3. **Settle.** A curator of that domain, or an administrator, marks it
   *answered* (name the page, or write a note) or *dismissed* (a reason is
   required). Settled gaps stay, and can be reopened.

- **Nothing is automatic.** Most misses are typos and partial words, so a search
  never creates a gap; a person reads the list.
- **Who sees it.** Administrators and the curators of the gap's domain. Anyone
  else is told the gap does not exist, because its text is what somebody typed.
  A curator can hand a gap to another domain.
- **Asked again.** The count is read live from the miss log, so it keeps
  growing. A gap that was answered and is then searched for again is marked, as
  the answer did not work.
- **Now finds.** An open gap lists the pages a search would find today, so work
  that has already closed it is visible.
- **History.** Tracking, routing, answering, dismissing and reopening are in
  `edit_history`, with the reason. The query text is not.
- **Not done.** Gaps from other sources (agent feedback, failed answers) and
  notifying a curator. The queue is read when they open it.
