# Domains: who decides

Borrowed from Databricks' Ontology Manager, which lets a team such as Finance
curate its own definitions. Until this, anybody who could *see* a wiki page
could confirm, reject, rename or merge it, because the only permission in the
store was about documents. Right for one team; wrong for an organisation.

## The rule

A **domain** is a business area. Object types are assigned to one as the default
home of their pages, and a single page can be moved. A page has at most one
*effective* domain: its own placement, else its type's, else none.

A domain **with curators is stewarded**: only they and administrators may
confirm, reject, rename, describe or merge its pages, or link and unlink its
sources. A domain **with no curators is open**, as is a page with no domain, so
a store that sets nothing up behaves exactly as before.

Stewardship governs *deciding*. It does not hide anything (what you may see is
still the documents' rule, `visibility.py`) and it does not stop anyone
proposing a page or flagging a conflict.

## Decisions worth knowing

- **Merging needs both pages.** Folding a page into a stewarded one, or out of
  it, decides on both.
- **Moving a page** needs you to be able to decide on it where it is, and to be
  a curator of where it is going if that domain is stewarded. Otherwise a
  non-curator could move a page out of a stewarded domain and then confirm it.
- **Assigning a type is administrator-only**, because it changes who decides on
  every page of that type.
- **Delegation.** Administrators and a domain's curators can add curators. A
  curator cannot remove the last one: that would silently open the domain.
  A disabled curator still counts, so a departure locks a domain to
  administrators rather than opening it.
- **Retiring, not deleting.** A retired domain governs nothing and its pages
  fall back to their type's domain. Associations are deleted but every removal
  is in `edit_history` with what was removed.
- **Flat.** No subdomains. A page that belongs to two areas is a sign the areas
  are cut wrong, and a tree turns "who decides" into a question of inheritance.
- **The agent follows the same rule.** `orpheus_record_comparison` decides on
  two pages, so it asks `auth.require_curator` like the API does. It went
  through core functions directly and would otherwise have been a door beside
  the gate.

## Not done

Ontology candidate review is still administrator-only; it is about types, not
pages, and has no domain to scope it to. Conflict (tension) review is not
gated: accepting that two documents disagree is a reading, not a decision on a
page. Both are easy to add if you want them stewarded too.

## Upgrading

Adds migration 17 (four tables). Existing stores need `orpheus migrate`; the
server refuses to run against one that is behind.
