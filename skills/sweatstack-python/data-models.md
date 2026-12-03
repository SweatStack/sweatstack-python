# Data models

Import everything from `sweatstack`: `from sweatstack import Sport, Metric, ActivitySummary`.

## Sport (OpenSportTaxonomy)

`Sport` is OpenSportTaxonomy's type: dotted codes (`cycling.road`) plus `+modifiers`
(`cycling+stationary` for an indoor trainer).

```python
from sweatstack import Sport

Sport("cycling.road")           # a known sport; raises on an unknown code
Sport.parse("kitesurfing")      # tolerant: use for external input
sport.label                     # "road cycling"
sport.parent                    # Sport("cycling")
sport.is_subsport_of(Sport("cycling"))
sport.modifiers                 # e.g. {Modifier.STATIONARY}
str(sport)                      # "cycling.road", the wire value
Sport.all()                     # every standard sport
```

Filters take strings or `Sport`: `client.activities.list(sport="cycling")` matches every
cycling sub-sport. Sports in responses are always parsed, so a sport newer than the installed
taxonomy is preserved (`is_standard` is `False`) instead of failing.

## Metric, Scope, DailyMeasure

- `Metric`: data streams such as `power`, `speed`, `heart_rate`, `cadence`, `altitude`,
  `distance`, `temperature`, `core_temperature`, `smo2`, `lactate`, `rpe`. `metric.display_name()`
  gives a readable form. Open set: unknown values from a newer server still parse.
- `Scope`: `Scope.activities_read` (`"activities:read"`), `activities_write`, `wellness_read`, `wellness_write`, `reproductive_health_read`, `reproductive_health_write`, `workouts_read`, `workouts_write`, `sharing_read`, `sharing_write`, `openid`, `profile`, `email`, `offline_access`, `admin`; `data_read` and `data_write` are the retired bundles. Open set.
- `DailyMeasure`: `body_mass`, `body_fat_pct`, `resting_hr`, `hrv`, `sleep_duration`,
  `sleep_altitude`, `menstrual_cycle_day`. Open set.

## Response models (Pydantic)

- **ActivitySummary** (`activities.list()`): `id`, `sport`, `start`, `end` (UTC), `start_local`,
  `end_local` (naive local wall-clock), `duration`, `metrics` (the streams the activity has),
  `summary` (per-metric aggregates, e.g. `summary.power.mean`; every field optional;
  `summary.location.polyline` is the track as a Google encoded polyline, precision 5, for a small
  map, and `summary.location` is `None` without GPS), `laps`,
  `traces`, `tags`, `source_id`, `platform`, `app_metadata`, `attribution`.
- **ActivityDetails** (`activities.retrieve()`, `latest()`): the summary plus `distance`,
  `devices`.
- **TraceDetails**: `id`, `timestamp`, `timestamp_local`, `lactate`, `rpe`, `notes`, `power`,
  `speed`, `heart_rate`, `vo2`, `sport`, `tags`, `test_id`, `activity`, `lap`, `test`,
  `test_match`, `app_metadata`.
- **TestSummary** / **TestDetails**: `id`, `title`, `sport`, `start`, `end`, `start_local`,
  `end_local`, `results` (`TestResults`: thresholds `lt1`, `lt2`, `vt1`, `vt2`, `mlss`, `fatmax`
  as `Marker`s, plus `vo2max`, `critical_power`, `w_prime`, ...), `tags`, `created_by`;
  `TestDetails` adds the resolved `traces` and overlapping `activities`.
- **DailyResponse**: `date`, `value`, `status`, and on a stored day who wrote it and where it came
  from: `writer` (`WriterKind`, closed: `athlete`, `application`, `sweatstack`), `application_id`
  (the app, when the writer is one) and `platform` (an open string such as `garmin_connect`, or
  `None`; `garmin_connect` is data that came through Garmin's API, `garmin_device` is Garmin data
  read off the device or from the athlete's own export, both attributed "Garmin"). All three are `None` on an estimated or missing day. `SourceResponse`, markers and max
  efforts carry the same three fields. In a pandas frame `writer` holds `WriterKind` members;
  in Polars and Arrow, strings.
- **`attribution`** on activities, traces' activities, dailies, sources, markers and max efforts:
  the line to show next to the data (`"Garmin"`), or `None` when it came from no platform. Show
  it next to the data, near its title; Garmin requires it for Garmin data. The server composes
  it: never build it from `platform`.
- **SourceResponse** (`activities.upload()`, `sources.list()`, `sources.retrieve()`): `id`,
  `filename`, `type`, `status` (`processing`, `processed` or `failed`), `error` (`code`,
  `message`), `activity_ids` (the activities made from the file), `created_at`, `external_id`,
  `writer`, `application_id`, `platform`, `attribution`. An activity's `source_id` is its
  source's `id`.
- **UserSummary** (`users.list()`): `id`, `first_name`, `last_name`, `display_name`, `scopes`,
  `is_managed`.
- **UserResponse** (`users.create()`, `retrieve()`, `update()`): `id`, `first_name`,
  `last_name`, `display_name`, `admin`, `is_managed`, `registered_at`.
- **SourceResponse** (`activities.upload()`): `id`, `type`, `filename`, `status` (`processing`,
  `processed`, `failed`), `error`, `activity_ids`, `created_at`, `writer`, `application_id`,
  `platform`, `external_id` (set on a file an app relayed).
- **UserInfoResponse** (`oauth.userinfo()`): `sub`, `name`, `given_name`, `family_name`,
  `email`, `email_verified` (`None` whenever `email` is), `registered_at`, `is_managed`, `issue`.
- **`is_managed`** on `UserSummary`, `UserResponse` and `UserInfoResponse`: a coach or an app
  manages the account, so it has no SweatStack sign-in of its own. Send such a user to the
  Portal, never to the SweatStack web app.
- **AccountStatusResponse** (`profile.status()`, beta): `issue` (`StatusIssueResponse | None`:
  `code` (open set), `status` (`CapabilityStatus`: `ready`, `syncing`, `action_required`,
  `unavailable`), `message` (display only), `destination` (`PortalDestination | None`)) and
  `capabilities` (`dict[Capability, CapabilityStatus]`). Branch on `status`, show `message`,
  show a button only when `destination` is set, and on click pass it to
  `portal.sessions.create()`.
- **PortalSessionResponse**: `url` (opaque; never build one by hand).
