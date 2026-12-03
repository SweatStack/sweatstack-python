# Plan 015: Sources, and deleting activities

## Status

- **BUILT, 2026-12-03.** `make check` green; `test_wire_names` passes for all four methods
  against the production OpenAPI document. Not released.
- **Ships as 0.105.0**, a minor release. Only additions, so no Upgrading section.
- **Effort:** two to three hours. No server change, no schema regeneration: `SourceResponse`,
  `SourceStatus` and `WriterKind` are in `openapi_schemas.py` already.
- **Process:** red-green. Write the tests in [Tests](#tests) first.

> **Public repository.** This file is published with the code. It names no app and no user, and
> holds nothing learned from server traffic (AGENTS.md, "Public repository"). The OpenAPI
> descriptions of these endpoints mention internal plan numbers: don't copy them into docstrings.

## Summary

The SDK cannot delete an activity. That is not a gap in the SDK alone: the API has no
`DELETE /activities/{id}`. Activities are deleted with the **source** they were made from, the
file that was uploaded or synced, and one source can make several activities (a multisport FIT
file, for one). The API has a `/sources` group for this, and the SDK covers none of it:

| Endpoint | What it does |
|---|---|
| `GET /api/v1/sources` | The user's sources, newest first. Filters: `status`, `writer`, `platform`, `created_after`, `created_before`; `limit` (default 50) and `offset`. |
| `GET /api/v1/sources/{source_id}` | One source: `status`, `error`, `activity_ids`. Resolves the `source_id` every activity carries. |
| `DELETE /api/v1/sources/{source_id}` | Deletes the source **and every activity made from it**. An app deletes the files it relayed; the user, with a token of their own, any of their sources. `404` otherwise. Each deleted activity fires `activity_deleted`. |
| `DELETE /api/v1/sources?external_id=...` | Deletes the file the app relayed under its own `external_id`, and its activities: for when the platform it came from deleted it. |

After this plan:

```python
# Delete an activity: say what goes with it, then delete its source.
activity = client.activities.retrieve(activity_id)
source = client.sources.retrieve(activity.source_id)
print(source.filename, source.activity_ids)
client.sources.delete(source.id)

# An app mirroring a deletion on the platform it relays from.
client.sources.delete_relayed(external_id="1001")

# What became of an upload.
[source] = client.activities.upload("ride.fit")
client.sources.retrieve(source.id).status

# Sweep for uploads that are still processing.
client.sources.list(status="processing", created_after=yesterday)
```

## Decisions

| | Decision | Why |
|---|---|---|
| D1 | **A new namespace, `client.sources`**, with `list`, `retrieve`, `delete` and `delete_relayed`. | R1 and R2: `/sources` is its own URL segment. |
| D2 | **No `activities.delete()`.** | It would have to delete the whole source, and so other activities the caller never named. A destructive call must say its scope in its name, so the caller writes `sources.delete(...)`. Also R1: the endpoint is not under `/activities`. |
| D3 | **Two methods for the two `DELETE`s: `delete(source_id)` and `delete_relayed(*, external_id)`.** | One method per endpoint is a suite invariant: `tests/test_docstrings.py` requires exactly one `Endpoint:` line, and `tests/test_wire_names.py` checks a method's parameters against that one operation. A single `delete(source_id=None, *, external_id=None)` reads well, but needs an exactly-one-of check, typing overloads and an exception in two tests. Two methods need none of that. |
| D4 | **The name `delete_relayed`.** R2 to R7 give no name for a `DELETE` on a collection addressed by a query parameter, so this is a deliberate deviation, listed in AGENTS.md. | "Relayed" is the API's own word for this case (the operation is "Delete Relayed Source") and the word `activities.upload` already uses for apps that pass on files from a platform. `delete_by_external_id` names the wire parameter twice and says nothing about who may call it. |
| D5 | **Both deletes return `None`.** | The server answers `204` with no body, as for `traces.delete` and `tests.delete`. To know what goes with a source, retrieve it first; the docstring says so. Returning the source would take two requests and a race, which is the kind of composite AGENTS.md rules out. |
| D6 | **`list` returns models and takes no `output=`.** | A source is about where data came from, used for reconciliation, not for grouping and plotting: control plane under "Output backends". |
| D7 | **`list` pages with `_paginate`, `page_size=50`, `limit=50` by default.** | 50 is the server's default page size and the only one the public contract promises. The SDK default `limit` follows the endpoint's, as `tests.list` does. |
| D8 | **`created_after` and `created_before` are `datetime` and must be timezone-aware** (`_require_aware`). `_require_aware` also raises a `TypeError` naming the parameter for a `date`, which today fails with `AttributeError: 'datetime.date' object has no attribute 'tzinfo'`. | The wire type is a date-time, not a date like `activities.list`. A naive instant is ambiguous, and failing fast beats filtering on the wrong hour. Callers used to `activities.list(start=date(...))` will pass a `date`; the error should say what to pass instead. The `TypeError` helps every write that takes a timestamp too. |
| D9 | **`status: SourceStatus \| str`, `writer: WriterKind \| str`, `platform: str`.** Export `SourceStatus`. | Enum params accept `Enum \| str`. `platform` is a single string in the contract, not repeatable. `SourceStatus` is in a signature, so it must be importable from `sweatstack`. |
| D10 | **No retry special case.** A `DELETE` whose response is lost is retried, and the retry gets `404`. The docstrings say so in one line. | `traces.delete` and `tests.delete` behave the same today. A `missing_ok=` flag on two methods would be a one-off; if it is ever wanted, it is wanted for every delete. |

## Changes

1. **`src/sweatstack/resources/sources.py`**, new: `class Sources(Resource)`, following the method
   template in AGENTS.md.
   - `list(*, status=None, writer=None, platform=None, created_after=None, created_before=None,
     limit=50, offset=0) -> builtins.list[SourceResponse]`. Sends only the filters given. Enums go
     through `_enums_to_strings`, datetimes through `_require_aware(...).isoformat()`.
   - `retrieve(source_id) -> SourceResponse`.
   - `delete(source_id) -> None`: `_request("delete", f"/api/v1/sources/{source_id}")`.
   - `delete_relayed(*, external_id: str) -> None`:
     `_request("delete", "/api/v1/sources", params={"external_id": external_id})`.
2. **`src/sweatstack/resources/__init__.py`**: export `Sources`.
3. **`src/sweatstack/client.py`**: `@cached_property def sources(self) -> Sources`, docstring
   "Uploaded and synced files, and the activities made from them: `/api/v1/sources/...`". The
   module level mirrors it with no further change (`RESOURCES` is discovered). Import
   `SourceStatus` and add it to `__all__`.
4. **`src/sweatstack/schemas.py`**: re-export `SourceStatus`.
5. **`src/sweatstack/resources/activities.py`**:
   - `upload`, Returns: "`status` starts as `"processing"`; follow it with
     `client.sources.retrieve(source.id)`."
   - The `Activities` class docstring: one line, "To delete an activity, delete its source:
     `client.sources.delete(activity.source_id)`."
6. **AGENTS.md**: under "Deliberate deviations", "`DELETE /sources?external_id=` is
   `sources.delete_relayed`: the rules give no name for a delete addressed by a query parameter."
   Add `sources.py` to the project shape.

### What the docstrings must say

`delete`:

- Deletes the source and **every activity in its `activity_ids`**, permanently. Each fires
  `activity_deleted` to apps with webhooks.
- For a source synced from a platform: the Q1 sentence.
- An app may delete only the files it uploaded; a user's own token, any of their sources.
- `SweatStackNotFoundError` if the source does not exist **or the token may not delete it**: the
  API answers `404` in both cases, on purpose.
- A retry after a lost response may raise `SweatStackNotFoundError` for a delete that succeeded.
- Example: retrieve, print `activity_ids`, delete.

`delete_relayed`:

- For an app that relayed the file with `activities.upload(..., external_id=...)`: deletes that
  file and its activities, for example when the platform deleted the activity.
- Uploading the same `external_id` again afterwards creates a new source.
- Same `404` and retry lines as `delete`.

`list`:

- Newest first.
- The `status` filter matches the **stored** status. A source stuck in processing past the
  server's timeout can read as `failed` in `.status` and still match `status="processing"`.
  That is the sweep the filter is for, and the docstring says so, so nobody files it as a bug.

## Tests

`tests/test_sources.py`, faking `Client._request` as in `tests/test_resources.py`:

1. `retrieve` sends `GET /api/v1/sources/src_123` and returns a `SourceResponse`.
2. `delete` sends `DELETE /api/v1/sources/src_123` and returns `None`.
3. `delete_relayed(external_id="1001")` sends `DELETE /api/v1/sources` with
   `params == {"external_id": "1001"}` and returns `None`.
4. `list()` sends no filters, only `limit` and `offset`.
5. `list(status=SourceStatus.processing, writer="application", platform="strava",
   created_after=aware, created_before=aware)` sends `"processing"`, `"application"`,
   `"strava"` and two ISO strings with offsets.
6. `list(created_after=naive)` raises `ValueError` and `list(created_after=date(...))` raises
   `TypeError`, both naming `created_after`, before any request.
7. `list(limit=120)` pages: three requests of 50, 50 and 20.
8. `tests/test_public_surface.py`: add `"sources"` to `EXPECTED`. Its existing tests then cover
   the module-level mirror and `Client.__new__`.

The existing suites cover the rest: `test_docstrings` (one `Endpoint:` line and an example per
method), `test_skill` (fails until `api.md` lists the methods), `test_docs_check` (snippets run
against the SDK), and `test_wire_names` with `SWEATSTACK_OPENAPI_JSON` set: run it once by hand.

## Docs and skill

- `skills/sweatstack-python/api.md`: a `## sources: /api/v1/sources/...` section with the four
  methods, between `dailies` and `profile`.
- `skills/sweatstack-python/SKILL.md`:
  - "Names follow the URL": add `sources` to the namespace list, and the row
    `DELETE /api/v1/sources/{id}` → `client.sources.delete(id)`.
  - "Rules agents get wrong", a new bullet: "**Delete an activity by deleting its source:**
    `client.sources.delete(activity.source_id)`. That deletes every activity in the source's
    `activity_ids`; retrieve the source and check them first. There is no
    `activities.delete`." This is where agents look for a delete, so it is where the hint
    belongs (see Not doing, N1).
  - The "Dates are `datetime.date` for filters" bullet gets its one exception:
    `sources.list(created_after=..., created_before=...)` takes aware `datetime`s.
- `data-models.md`: `SourceResponse` next to `source_id`.

### docs.sweatstack.no (the `sweatstack.no` repository)

- `learn/python/reference/sources.md`, with its nav entry and a row in the reference index.
- `learn/data/activities.md`: a "Delete an activity" section (endpoint, Python and cURL, scope,
  who can delete, synced activities, `404`); Python tabs for polling a source and for deleting a
  relayed file.
- `hooks/openapi_split.py`: the comment on the skipped `sources` tag names both sections.
- `make check-python` and `make build-docs` pass against this checkout. Deploy only after the
  SDK release: the snippets need 0.105.0.

## CHANGELOG, under `[Unreleased]`

```markdown
### Added
- `client.sources`: the files uploaded or synced for a user, and the activities made from them.
  `sources.list()` filters by status, writer, platform and creation time; `sources.retrieve()`
  shows what became of an upload.
- Deleting activities: `client.sources.delete(source_id)` deletes a source and every activity
  made from it. An activity's source is `activity.source_id`. Check
  `sources.retrieve(...).activity_ids` first: one file can hold more than one activity.
- `client.sources.delete_relayed(external_id=...)`: an app deletes a file it relayed, by its
  own ID, for example when the platform it came from deleted the activity.
- `SourceStatus` is exported from `sweatstack`.
```

## Release

`make check`, then `make publish` as for 0.104.0. Nothing to coordinate with the server: the
endpoints are live.

## Resolved question

**Q1: Does a deleted source that SweatStack synced come back?** Answered 2026-12-03: yes, when
the platform sends it again. A reconnect is a clean start and imports everything again, and an
update for the activity from the platform re-adds it: an update is new information, and the
server can't tell why it was sent. The `delete` docstring says so in one sentence, describing the
cause and not the connection state, so it promises nothing the server doesn't keep:

> The activities stay deleted unless the platform sends them again: when the athlete changes the
> activity there, or when the integration is reconnected.

## Not doing

- **N1: a teaching `AttributeError` for `activities.delete`.** It would read well, but it needs a
  `__getattr__` on `Resource` and a second table beside `_renames.REMOVED_IN`, a mechanism kept
  forever for one sentence. The class docstring, the `sources.delete` docstring, the skill and the
  CHANGELOG reach the same people. Revisit if SDK users ask for it.
- **N2: `activities.delete(activity_id)` as a composite.** See D2.
- **N3: returning the deleted source from `delete`.** See D5. If the API one day answers the
  `DELETE` with the deleted source, `delete` returns it then: changing `None` to a model breaks
  no caller.
- **N4: a wait-until-processed helper** (`sources.wait(source_id)`). Polling `retrieve` is three
  lines, and a timeout policy is the caller's. Add it only if a real workflow is awkward without.
- **N5: `X-Total-Count`.** `_paginate` stops on a short page, and no other list exposes a total.
- **N6: a dataframe `output=` on `list`.** See D6.
