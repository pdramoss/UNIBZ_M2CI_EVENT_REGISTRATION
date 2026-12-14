# Usability evaluation — Jakob Nielsen's ten usability heuristics

Heuristic evaluation of the Flask user interface in `web/`, covering all eight Jinja
templates, `web/app.py`, `web/static/style.css` and both progressive-enhancement scripts.
The API and the gateway are out of scope except where the UI surfaces their output.

**Result: 20 findings — 6 high, 8 medium, 6 low.** The six high-severity findings have been
fixed; the remaining 14 are recorded here with their evidence so the decision to defer them
is explicit rather than accidental.

| Severity | Found | Fixed | Deferred |
| --- | --- | --- | --- |
| High | 6 | 6 | 0 |
| Medium | 8 | 0 | 8 |
| Low | 6 | 1 | 5 |

## What the interface already did well

Worth recording, because these are the parts an evaluation should not disturb:

- **Server-side sessions** (Flask-Session over a `FileSystemCache`) keep the bearer token out
  of the browser cookie, asserted by `tests/unit/test_web_app.py`.
- **Progressive enhancement**: the password toggle is `hidden` until `login.js` reveals it,
  and the derived registration date renders server-side before `registration_form.js` runs.
- **Error prevention by design**: a registration's date is taken from the chosen event
  (`_event_date`) rather than typed, and the event picker shows name, date and id together.
- **Accessibility groundwork**: `scope="col"` on table headers, `:focus-visible` rings on
  every interactive element, `aria-label` on both navs, `role="alert"` on form errors,
  `aria-live="polite"` on the derived date, `aria-pressed` on the toggle, decorative images
  with `alt=""` and `aria-hidden`, and a 44px minimum height on inputs and buttons.
- **One token system**: colour, type, radius and spacing all come from `:root` custom
  properties, so the contrast repairs below were two token swaps rather than a sweep.

---

## 1. Visibility of system status

**HIGH — no current-page indicator. Fixed.**
Neither nav marked the active section; `aria-current` appeared nowhere in `web/`, and every
link rendered identically. Fixed with a `nav_link` macro in `base.html` that sets
`aria-current="page"` when `request.path` matches the target or sits under it (so
`/events/5/edit` still shows *Events* as the current section), plus a
`nav a[aria-current="page"]` rule giving it the accent colour **and** an underline — location
is not signalled by colour alone.

**MEDIUM — pagination exposes a raw offset. Deferred.**
`list.html` renders "Showing 100 record(s) from 0". `offset` is an API implementation detail;
a page number and a total would say where the user is. `_pagination_values` (`app.py`) and
the `Previous`/`Next` pair would both need to change.

*Satisfied otherwise:* flash messages confirm every create, update, delete and login in a
`role="status"` container; the header shows the signed-in username and role.

## 2. Match between the system and the real world

**HIGH — API errors reached the user as transport diagnostics. Fixed.**
`APIClient.request` formatted every failure as `f"HTTP {error.code}: {detail}"`, and a
FastAPI 422 detail was `json.dumps`-ed, so a missing field read literally as
`HTTP 422: [{"type": "missing", "loc": ["body", "email"], "msg": "field required"}]`.
Fixed: `_field_errors_from_detail` unpacks the 422 list into one message per field; a plain
string detail is kept **verbatim** because `common/messages.py` has already localized it for
the request's `Accept-Language`, and replacing it would discard the Spanish catalogue; only a
missing or structural detail falls back to a `STATUS_MESSAGES` sentence.

**HIGH — the navigation and the page it opened used different words. Fixed.**
The nav item said "Clients" and opened a page headed "Users"; the header's "Sign Up" opened a
form headed "Create user". Fixed with `RESOURCE_LABELS` in `app.py` mapping each resource to a
singular and plural display name (`users → Client / Clients`), exposed to every template
through a context processor and used in headings, titles, back-links and flash messages. URLs
stay `/users`, `/events`, `/registrations`, mirroring the API paths the gateway routes on.

**MEDIUM — table and detail labels are derived API keys. Deferred.**
`key|replace('_',' ')|capitalize` turns `user_id` into "User id" and `event_id` into
"Event id". `DETAIL_FIELD_LABELS` holds only two entries; it needs one per column.

## 3. User control and freedom

**HIGH — delete was a single unconfirmed click on an irreversible action. Fixed.**
`list.html` and `detail.html` both posted straight to the delete endpoint: no confirmation,
no undo, and the record about to be destroyed was never named. Fixed by making
`/<resource>/<id>/delete` accept GET as well as POST — the same `methods=["GET", "POST"]`
shape `edit_record` already uses — where GET reads the record and renders a new
`confirm_delete.html` naming it, stating that the action cannot be undone, listing its fields,
and offering "Delete event" / "Keep event" rather than Yes/No. The POST arm is byte-for-byte
unchanged, which is deliberate: `tests/e2e/test_web_registration_workflow.py` posts to that
URL directly with only a `csrf_token`, so a confirmation **page** preserves that contract
where an extra required field would have broken three E2E deletes. It also needs no
JavaScript, and it resolves an inconsistency noted under heuristic 4.

**MEDIUM — no Cancel on forms. Deferred.** Only a back-link above the heading.

**MEDIUM — a forced login loses the destination. Deferred.**
`_require_role` flashes and redirects to `/login`, and a successful login then lands on the
index, so the user has to navigate back to what they were trying to reach.

*Satisfied otherwise:* back-links on every detail and form page; logout is a CSRF-protected
POST, not a link a crawler can follow.

## 4. Consistency and standards

**Covered by the fixes above.** The same destructive action used to be a plain text link in
the list and a filled danger button on the detail page; both are now a link to one shared
confirmation screen. The nav/heading wording mismatch is finding 2 above.

**LOW — the password toggle exists only on login. Deferred.** The sign-up and
create-account forms have a password field with no reveal.

*Satisfied otherwise:* one button system (`.button`, `.secondary`, `.danger`, `.small`),
one form layout, consistent `.eyebrow` + `h1` page headers, native `<label for>` on every
control, and real `<table>`, `<dl>`, `<nav>`, `<main>` and `<footer>` elements.

## 5. Error prevention

Addressed by the delete confirmation under heuristic 3 — the highest-value prevention in the
app, since deletion is the only unrecoverable action in the interface.

**MEDIUM — three preventable submissions still fail server-side. Deferred.**
`capacity` accepts `min="0"` when an event with no seats is meaningless; event dates accept
dates in the past; and a full event is only rejected after submit, because `_event_options`
(`app.py`) reads `id`, `name` and `date` but not `available_seats`, so the picker cannot grey
out or label an event that has no room left.

*Satisfied otherwise:* `required` on every mandatory field, `type="email"`/`date`/`number`
for native validation, `min="0"` on numbers, the registration date derived rather than typed,
and the row limit bounded at 1–500 on both the client and the server.

## 6. Recognition rather than recall

**HIGH — the login form had no visible labels, at 2.44:1 contrast. Fixed.**
Both labels were `.visually-hidden`, leaving the placeholder as the only on-screen cue — so
the field's identity disappeared the moment the user typed, which is also the single most
common form-accessibility failure. Those placeholders were additionally the two worst contrast
results in the app (table below). Fixed by making both labels visible in `login.html` while
keeping the placeholders as examples, and by raising both placeholder tokens to `--muted`.

**MEDIUM — registrations identify their event by raw id. Deferred.**
The registrations table shows `event_id` as a bare integer, so a client has to remember which
id was which event. The list would need the event name joined in for display.

## 7. Flexibility and efficiency of use

**MEDIUM — no search, filter or sort on any list. Deferred.** The only control is the row
limit; finding one record among hundreds means paging. The API supports `limit`/`offset` only,
so this needs API work too and is the largest deferred item.

## 8. Aesthetic and minimalist design

**LOW — `.eyebrow` is `.72rem` (≈11.5px), below the 12px body minimum, and `--lh: 1.4` sits
under the 1.5 guideline. Deferred.** Both are system-wide token changes.

*Satisfied otherwise:* the layout is uncluttered and consistent, wide tables scroll inside
`.table-wrap` instead of breaking the page, the empty state explains itself, and the grids are
`auto-fit`/`minmax` rather than fixed columns.

## 9. Help users recognize, diagnose and recover from errors

**HIGH — errors appeared only at the top of the form, never on the field. Fixed.**
A failed submit showed one paragraph above the form with no indication of which field caused
it. Fixed with both layers the WCAG pattern calls for: a focusable error summary
(`_form_errors.html`, `role="alert" tabindex="-1" autofocus`) linking to each failing field by
anchor, **and** an inline `.field-error` under each one, tied to its control with
`aria-invalid="true"` and `aria-describedby`. Each inline message carries a `!` glyph as well
as the danger colour, so the error is not conveyed by colour alone. Entered values already
survived a failed submit and the password was already blanked — both kept.

**HIGH — `abort(404)` and uncaught 500s rendered Flask's unstyled default page. Fixed.**
`web/` registered no error handler at all, so an unknown resource dropped the user out of the
application entirely — no header, no navigation, no way back. Fixed with `@app.errorhandler`
for 404 and 500 inside `create_app`, both rendering the existing `error.html`.

## 10. Help and documentation

**MEDIUM — there is no help anywhere. Deferred.** No field guidance (password rules, what
capacity or age mean), and the footer refers to "the documented API" without linking the
Swagger UI the gateway already serves at `/docs/accounts`, `/docs/events` and
`/docs/registrations`.

---

## Changed since this evaluation

A client profile screen was added afterwards at `/profile`, where a signed-in client reads
and edits their own account and changes their password as two separate forms. It reuses the
error summary and `.field-error` pattern recorded under heuristic 9, and it resolves one
deferred item under heuristic 6 for the account itself: a client no longer has to find their
own row in the Clients directory by id. The same change made user records
owner-or-administrator only, so the Clients directory and the per-record pages under
`/users` are now administrator-only and the signup form at `/users/new` is the one public
path. The deferred findings about the registrations table's bare `event_id`, list search and
pagination are unaffected.

## Measured colour contrast (WCAG 1.4.3)

Computed from the tokens in `web/static/style.css`. Only the placeholders failed, and they
failed on the one form where the placeholder was doing the label's job.

| Pair | Before | After | Verdict |
| --- | --- | --- | --- |
| Login placeholder (`--grey-35` on `--surface`) | **2.44:1** | **5.92:1** | fixed |
| Other placeholders (`--grey-40` on `--bg`) | **2.99:1** | **6.04:1** | fixed |
| `--muted` on `--bg` / `--surface` / `--surface-raised` | 6.04 / 5.92 / 5.26:1 | unchanged | pass |
| `--accent` link and eyebrow on `--bg` / `--surface` | 14.8 / 14.5:1 | unchanged | pass |
| `--danger` text on `--danger-bg` | 5.42:1 | unchanged | pass |
| `--on-accent` on `--accent` / on `--danger` | 14.5 / 6.14:1 | unchanged | pass |
| `--grey-75` auth subtitle, `--grey-70` footer bar | 9.27 / 8.30:1 | unchanged | pass |

## Remaining low-severity findings (deferred)

- No skip-to-content link before the header nav.
- No `prefers-reduced-motion` guard on the `.card:hover` transform.
- `.button.small` is 36px high and the table's View/Edit/Delete controls are inline text,
  under the 44px touch-target minimum. *(Partly mitigated: those controls now carry a
  visually-hidden record name, so their purpose is unambiguous to a screen reader.)*
- `lang="en"` is hardcoded while the API localizes its messages from `Accept-Language`, so a
  Spanish-speaking client sees English chrome around a Spanish error message.
- The data table had no `<caption>`. **Fixed** — `list.html` now carries a visually-hidden
  caption naming the resource and the rows shown.

## Files changed

| File | Change |
| --- | --- |
| `web/app.py` | `RESOURCE_LABELS`, `STATUS_MESSAGES`, `_sentence`, `_field_errors_from_detail`, `_resource_label`; `APIClientError.field_errors`; human error text in `APIClient.request`; GET arm on `delete_record`; 404/500 handlers; `field_errors` through `_render_form` |
| `web/templates/base.html` | `nav_link` macro setting `aria-current="page"` in both navs |
| `web/templates/confirm_delete.html` | New — names the record, warns, offers Delete / Keep |
| `web/templates/_form_errors.html` | New — focusable error summary linking to each field |
| `web/templates/form.html`, `account_form.html` | Error summary include, per-field `.field-error` with `aria-invalid` + `aria-describedby`, label lookups |
| `web/templates/list.html`, `detail.html` | Label lookups, delete via confirmation page, table caption, record names on row actions |
| `web/templates/login.html` | Visible `<label>`s instead of `.visually-hidden` |
| `web/static/style.css` | Placeholder contrast, `aria-current` styling, `.error-summary`, `.field-error`, `[aria-invalid]` borders, confirmation page |
| `tests/unit/test_web_app.py` | 6 new cases; the 422 case re-pointed from the removed `HTTP 422:` format to the user-facing text and field binding |

## How this was verified

```sh
ruff check .
python -m compileall -q common services web scripts
pytest tests/unit                      # 59 passed
docker compose up --build -d
set -a; . ./.env; set +a
API_BASE_URL=http://127.0.0.1:9000 GATEWAY_BASE_URL=http://127.0.0.1:9000 pytest -q -m e2e
```

The E2E run is what proves the delete endpoint's POST contract is intact: three of its steps
post to `/<resource>/<id>/delete` directly, bypassing the new confirmation page.
