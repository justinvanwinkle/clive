# Time zones in application code

Use this skill when implementing or reviewing time zones, timestamps, daylight
saving transitions, or date/time conversions in Python, Rust, Go, or PostgreSQL.

## Definitions

**Naive** and **aware** are standard Python `datetime` terms: a Python
`datetime` is aware when its `tzinfo` supplies a UTC offset, and naive
otherwise. **Fixed-offset aware** and **named-zone aware** are labels used
by this skill to distinguish two kinds of aware value. They are not separate
Python types or standardized terms across the four systems. **Instant**,
**UTC offset**, and **time zone** describe general time concepts, independent
of any one library.

- An **instant** is a specific point on the timeline. For example,
  `2024-07-01 16:00 UTC` is one instant everywhere on Earth.
- A **local date and time** is a wall-clock reading, such as July 1 at noon.
  Without more information, it does not identify an instant. A **calendar
  date**, such as July 1, has no time of day or instant by itself.
- A **UTC offset** is a difference from UTC at one instant, such as `-04:00`.
  It is not a set of rules for choosing offsets on other dates.
- A **named time zone** is a set of historical and future civil-time rules,
  usually identified by an IANA name such as `America/New_York`. Its offset
  can change with the date. Time-zone database updates can change future rules.
- A **naive datetime** has date and clock fields but no usable offset. Python's
  `datetime(2024, 7, 1, 12)` is naive. A program may *intend* it as UTC or
  New York noon, but that intention is not encoded in the value.
- A **fixed-offset aware datetime** has date and clock fields and a fixed UTC
  offset. `2024-07-01 12:00-04:00` identifies the instant `16:00 UTC`. It
  does not retain the identity or rules of `America/New_York`.
- A **named-zone aware datetime** has date and clock fields and a named zone.
  For example, New York noon in July 2024 has offset `-04:00`; New York noon
  in January 2024 has offset `-05:00`. When constructing one from local clock
  fields, a repeated hour can map to two instants and a skipped hour to none.

## What the distinction changes

All three representations can display the same July clock reading. A fixed
offset and a named zone even identify the same instant that day. Only the
named zone knows which offset applies to another date. An ISO 8601 string
containing `-04:00` does not preserve `America/New_York`:

```python
>>> from datetime import datetime
>>> from zoneinfo import ZoneInfo
>>> naive = datetime(2024, 7, 1, 12)
>>> offset = datetime.fromisoformat("2024-07-01T12:00:00-04:00")
>>> zoned = naive.replace(tzinfo=ZoneInfo("America/New_York"))
>>> print(naive.tzinfo, offset.tzinfo, zoned.tzinfo)
None UTC-04:00 America/New_York
>>> print(offset == zoned, offset.isoformat() == zoned.isoformat())
True True
>>> print(offset.replace(month=1), zoned.replace(month=1))
2024-01-01 12:00:00-04:00 2024-01-01 12:00:00-05:00
```

`replace(month=1)` changes clock fields to illustrate the rule difference;
it is not a way to validate or schedule a local time. The examples later show
how a named-zone datetime can still represent a skipped clock reading.

These values answer different questions. A naive `2024-07-01 12:00` answers
"what do the clock fields say?" but not "when did it happen?" Attaching the
known New York zone interprets those fields as July noon there, an instant at
`16:00 UTC`. If the value instead came from an event already recorded at
`16:00 UTC`, converting that instant to New York also displays noon. The two
operations happen to produce the same July result, but they start with
different information: interpreting a wall reading versus displaying an
existing instant. Attaching a zone to an already-aware instant without
conversion changes its meaning.

Now consider a meeting at noon every day. July's `12:00-04:00` is one
occurrence. Reusing `-04:00` for a January noon gives `16:00 UTC`, which is
`11:00` in New York that January. The named zone gives the intended January
noon as `12:00-05:00`, or `17:00 UTC`. Store the local meeting time and zone
name to calculate future occurrences. A timestamp with an offset is sufficient
to record one occurrence, not the recurrence rule.

For a completed event, keep an aware instant (often UTC) and convert it to
the desired zone for display. For a recurring appointment, decide what happens
when a scheduled local reading is skipped or repeated by a DST transition.

For elapsed time, subtract or add instants in UTC. For "same clock time on the
next date," advance the local calendar date and resolve it in the named zone.
These differ at DST transitions, when a local day can span 23 or 25 hours.
PostgreSQL's `timestamptz` stores an instant, not the named zone supplied at
input; persist the zone separately when the schedule needs it.

## Python: computations that look right but are not

These examples use `America/New_York` and its 2024 DST changes. The expected
values below were checked with Python 3.14 and `zoneinfo`.

```python
>>> from datetime import UTC, datetime, timedelta
>>> from zoneinfo import ZoneInfo
>>> ny = ZoneInfo("America/New_York")
>>> spring = datetime(2024, 3, 9, 12, tzinfo=ny)
>>> wall_next = spring + timedelta(days=1)
>>> print(spring, "->", wall_next)
2024-03-09 12:00:00-05:00 -> 2024-03-10 12:00:00-04:00
>>> print(wall_next - spring)
1 day, 0:00:00
>>> print(wall_next.astimezone(UTC) - spring.astimezone(UTC))
23:00:00
```

Python ignores the offsets when subtracting aware datetimes with the *same*
`tzinfo` object. Use UTC conversion before subtraction to measure elapsed time.
At fall-back, noon November 2 to noon November 3 similarly reports one day,
but 25 hours elapse. `end.timestamp() - start.timestamp()` also measures elapsed
seconds, subject to the precision of floating-point timestamps.

```python
>>> fall = datetime(2024, 11, 2, 12, tzinfo=ny)
>>> fall_next = fall + timedelta(days=1)
>>> print(fall, "->", fall_next)
2024-11-02 12:00:00-04:00 -> 2024-11-03 12:00:00-05:00
>>> print(fall_next - fall)
1 day, 0:00:00
>>> print(fall_next.astimezone(UTC) - fall.astimezone(UTC))
1 day, 1:00:00
```

Addition has the opposite trap: Python keeps the wall clock, even when the
intent was an elapsed duration.

```python
>>> elapsed_next = (
...     spring.astimezone(UTC) + timedelta(hours=24)
... ).astimezone(ny)
>>> print(wall_next)
2024-03-10 12:00:00-04:00
>>> print(elapsed_next)
2024-03-10 13:00:00-04:00
```

For a daily appointment at noon, calendar arithmetic and the first result are
right. For a 24-hour expiry, add in UTC and convert back. Across fall-back,
24 elapsed hours after `2024-11-02 12:00-04:00` is `2024-11-03 11:00-05:00`,
not the next noon. A `timedelta(days=1)` is 24 hours as a duration; its effect
when added to an aware local `datetime` follows Python's wall-time arithmetic.

The spring-forward **gap** is a black hole in local clock readings: on March
10, `02:00` through `02:59:59...` did not occur in New York. `zoneinfo` permits
one to be constructed and even produced by arithmetic.

```python
>>> before = datetime(2024, 3, 10, 1, 30, tzinfo=ny)
>>> phantom = before + timedelta(hours=1)
>>> print(phantom)
2024-03-10 02:30:00-05:00
>>> print(phantom.astimezone(UTC).astimezone(ny))
2024-03-10 03:30:00-04:00
>>> print((before.astimezone(UTC) + timedelta(hours=1)).astimezone(ny))
2024-03-10 03:30:00-04:00
```

For user-entered wall times, reject or explicitly shift nonexistent readings.
Try both folds, round-trip through UTC, and deduplicate the surviving instants:

```python
>>> def possible_instants(wall, zone):
...     # wall is naive and represents a clock reading in zone.
...     candidates = set()
...     for fold in (0, 1):
...         instant = wall.replace(tzinfo=zone, fold=fold).astimezone(UTC)
...         if instant.astimezone(zone).replace(tzinfo=None) == wall:
...             candidates.add(instant)
...     return sorted(candidates)
...
>>> for wall in (datetime(2024, 3, 10, 2, 30),
...              datetime(2024, 11, 3, 1, 30),
...              datetime(2024, 7, 1, 12)):
...     print(wall, "->", [i.isoformat() for i in possible_instants(wall, ny)])
...
2024-03-10 02:30:00 -> []
2024-11-03 01:30:00 -> ['2024-11-03T05:30:00+00:00', '2024-11-03T06:30:00+00:00']
2024-07-01 12:00:00 -> ['2024-07-01T16:00:00+00:00']
```

This detects the gap but does not decide whether to reject it or how to move
it. Do not rely on `replace(tzinfo=ny)` or `fold` to validate existence.

The fall-back **fold** duplicates `01:00` through `01:59:59...` on November 3.
Without a fold decision, a local reading cannot identify an instant. Same-zone
comparison and subtraction ignore the distinction even when both offsets show
different values:

```python
>>> first = datetime(2024, 11, 3, 1, 30, tzinfo=ny, fold=0)
>>> second = first.replace(fold=1)
>>> print(first, second)
2024-11-03 01:30:00-04:00 2024-11-03 01:30:00-05:00
>>> print(first == second, second - first)
True 0:00:00
>>> print(second.astimezone(UTC) - first.astimezone(UTC))
1:00:00
>>> print(first + timedelta(hours=1))
2024-11-03 02:30:00-05:00
>>> print((first.astimezone(UTC) + timedelta(hours=1)).astimezone(ny))
2024-11-03 01:30:00-05:00
```

Use UTC instants to compare, sort, subtract, or advance by elapsed time. Keep
the named zone and explicit fold choice for a recurring local appointment.
There is no universal conversion for a skipped or repeated appointment: the
application must define what it means on those dates.

The subtraction rule also depends on the operands' *representations*. Python
uses wall-clock subtraction for the same `tzinfo` object, but elapsed-time
subtraction when the `tzinfo` objects differ. Serializing one endpoint with an
offset and parsing it back can therefore change the answer without changing
either instant:

```python
>>> la = ZoneInfo("America/Los_Angeles")
>>> start = datetime(2026, 11, 1, 1, 30, tzinfo=la, fold=0)
>>> end = datetime(2026, 11, 1, 4, 30, tzinfo=la)
>>> parsed_start = datetime.fromisoformat(start.isoformat())
>>> print(start)
2026-11-01 01:30:00-07:00
>>> print(end)
2026-11-01 04:30:00-08:00
>>> print(parsed_start)
2026-11-01 01:30:00-07:00
>>> print(end - start, end - parsed_start)
3:00:00 4:00:00
>>> print(end.astimezone(UTC) - start.astimezone(UTC))
4:00:00
```

The parsed value contains a fixed `-07:00` offset, not `la`. To measure elapsed
time, convert *both* operands to UTC before subtracting, regardless of how
they were parsed or stored. For a local calendar rule, use the named zone
instead; normalizing everything to UTC does not turn months into durations.

## Python and pandas

- `datetime.now()` and `datetime.fromtimestamp(seconds)` return naive system-
  local values. `datetime.utcnow()` returns naive UTC; naive `.timestamp()`
  interprets its value as system-local time. Use `datetime.now(UTC)` and
  `datetime.fromtimestamp(seconds, UTC)` for aware instants.
  On a New York host, `datetime.fromtimestamp(0)` is the naive
  `1969-12-31 19:00`, while `datetime.fromtimestamp(0, UTC)` is the aware
  `1970-01-01 00:00+00:00`. A naive `datetime(1970, 1, 1).timestamp()`
  returns `18000.0` on that host, not `0.0`.
- `aware.astimezone(ZoneInfo("America/New_York"))` converts an instant.
  `replace(tzinfo=...)` attaches a zone without converting clock fields;
  use it only when interpreting a known local wall time, after resolving DST
  ambiguity and nonexistent times. `ZoneInfo` uses IANA rules and `fold`
  distinguishes the two occurrences of a repeated hour. Constructing an
  aware `datetime` with a skipped local time does not reject it.
- If a storage adapter drops `tzinfo`, define what its naive stored values
  mean. If the adapter contract stores UTC clock fields, restore UTC on read
  before any conversion. Do not assume the host's local timezone, and do not
  relabel an already-aware input with `replace(tzinfo=UTC)`:

  ```python
  >>> logged = datetime.fromisoformat("2024-07-01T12:00:00-07:00")
  >>> print(logged.astimezone(UTC))
  2024-07-01 19:00:00+00:00
  >>> print(logged.replace(tzinfo=UTC))
  2024-07-01 12:00:00+00:00
  ```

  `replace(tzinfo=UTC)` is appropriate for a *naive* UTC value recovered
  under that explicit storage contract, not for the aware log timestamp.
- With legacy `pytz`, direct `tzinfo=pytz.timezone(...)` can select a historical
  local-mean-time offset. Use `localize()` for local input and `normalize()`
  after arithmetic; prefer `zoneinfo` in new code. The 2019 recommendation to
  use naive UTC or prefer `pytz` predates `zoneinfo` and is not current advice.
- In pandas, `tz_localize(zone)` interprets naive wall times and supports
  `ambiguous=` and `nonexistent=`. `tz_convert(zone)` converts aware instants;
  `pd.to_datetime(values, utc=True)` assumes naive inputs are UTC and converts
  aware inputs to UTC. Do not use it to label naive local data as UTC.

For example:

```python
>>> import pandas as pd
>>> gap = pd.Timestamp("2024-03-10 02:30")
>>> print(gap.tz_localize("America/New_York", nonexistent="shift_forward"))
2024-03-10 03:00:00-04:00
>>> print(gap.tz_localize("America/New_York",
...                       nonexistent=pd.Timedelta("1h")))
2024-03-10 03:30:00-04:00
>>> fold = pd.Timestamp("2024-11-03 01:30")
>>> print(fold.tz_localize("America/New_York", ambiguous=True))
2024-11-03 01:30:00-04:00
>>> print(fold.tz_localize("America/New_York", ambiguous=False))
2024-11-03 01:30:00-05:00
```

The default `tz_localize` raises on both the gap and the repeated hour.
`ambiguous="infer"` depends on surrounding sequence order and can fail on
sparse data. Choose a policy instead of using inference on unordered or
incomplete events.

`tz_localize(None)` removes a zone while keeping clock fields;
`tz_convert(None)` converts to UTC first and then removes the zone. For
`2024-07-01 12:00-04:00`, those give naive `12:00` and naive `16:00`
respectively. Prefer retaining an aware instant across boundaries.

## Calendar rules at application boundaries

**Weekly schedules:** Suppose a community center in Los Angeles hosts a class
every Friday at 19:00 local time. A calendar search stores its window as UTC
instants and asks which classes overlap that window. The July 5, 2024 class
starts at 02:00 UTC on *Saturday* July 6. Generating classes by UTC weekday
would put it on the wrong day. Generate candidate Fridays and start times in
`America/Los_Angeles`, resolve any ambiguous or nonexistent local time under
the schedule's policy, and convert each occurrence to UTC for overlap checks.
Convert the UTC search window to local dates to find candidate weeks, including
occurrences near both window edges. A DST change can move the UTC start time;
do not assume a fixed 168-hour gap or widen the search by a guessed hour.

```python
>>> print(datetime(2024, 7, 5, 19, tzinfo=la).astimezone(UTC))
2024-07-06 02:00:00+00:00
```

**Local dates and months:** Suppose a report groups events by the calendar
month in Los Angeles. A UTC range can find the events, but an event at
`2024-07-01 06:30 UTC` is June 30 at 23:30 there. Grouping by its UTC month
would count it in July instead of June. Convert each instant to the report's
zone before extracting the local weekday, hour, date, or month. Likewise,
convert both endpoints of a UTC-parsed period before applying a rule stated
in local calendar terms; UTC clock fields are not local clock fields.

```python
>>> event = datetime(2024, 7, 1, 6, 30, tzinfo=UTC)
>>> print(event.astimezone(la))
2024-06-30 23:30:00-07:00
>>> print(event.month, event.astimezone(la).month)
7 6
```

**Calendar terms versus elapsed durations:** If a contract requires at least
six calendar months, compare its end with the local six-month anniversary.
Specify what happens when the target month lacks the start day (for example,
August 31 plus six months). A calendar month is not a fixed number of hours
or days. For a 24-hour limit or a usage duration, compare UTC instants. A
grace interval is a product rule, not a remedy for mixing these calculations;
it can make a genuinely short interval pass. Test an exact anniversary and
an end just before it, along with both DST transitions.

**User-facing deadlines:** A service can compare deadline instants in UTC
while showing the deadline in a user's named zone. Convert the instant for
display; do not change its meaning or show the UTC clock label as local time.

## Rust

- `chrono::DateTime<Utc>` represents an instant. With a named-zone provider,
  `TimeZone::from_local_datetime` returns `LocalResult::Single`, `Ambiguous`,
  or `None`; handle all three when accepting wall-clock input. An offset alone
  is not a named zone's rule set.
- Example with a provider such as `chrono-tz`: New York `2024-03-10 02:30`
  maps to `LocalResult::None`; `2024-11-03 01:30` maps to
  `LocalResult::Ambiguous(first, second)`, one hour apart. Do not call
  `.single().unwrap()` on untrusted local input. Match the result and apply
  the same gap/fold policy as other languages.
- `DateTime<Tz> + Duration::hours(24)` advances an instant by 24 elapsed hours;
  it does not mean "same clock time tomorrow." For that, advance the local
  calendar date and resolve the resulting local time through the named zone,
  including `None` and `Ambiguous`. Check the crate and provider used by the
  project: `chrono` alone does not ship IANA timezone rules.
- In the `time` crate, `OffsetDateTime` carries an offset, not IANA rules.
  `to_offset` preserves the instant; `replace_offset` changes the instant while
  retaining local date/time fields. For `2024-07-01 12:00+02:00`, `to_offset`
  with `+00:00` gives `10:00+00:00`, while `replace_offset` gives
  `12:00+00:00`, a different instant. Choose deliberately.

## Go

- `time.LoadLocation("America/New_York")` obtains named-zone rules. An input
  with no zone parses as UTC with `time.Parse`, but in the supplied location
  with `time.ParseInLocation`. Avoid ambiguous abbreviations in wire formats;
  unknown abbreviations can create a fabricated zero-offset location.
  For `"2024-07-01 12:00"`, `time.Parse("2006-01-02 15:04", value)` means
  `12:00 UTC`; `time.ParseInLocation` with New York means `16:00 UTC`.
- `time.Date` may select either side of a repeated or skipped local time and
  does not guarantee which. Validate and resolve user-entered local times when
  that matters. `Time.AddDate(0, 0, 1)` advances a calendar day in the value's
  location; `Time.Add(24 * time.Hour)` advances 24 elapsed hours.
- For example, New York noon on March 9, 2024 plus `AddDate(0, 0, 1)` is
  March 10 noon (`-04:00`), 23 elapsed hours later. `Add(24*time.Hour)` is
  March 10 13:00 (`-04:00`). On November 2, `AddDate(0, 0, 1)` reaches noon
  25 elapsed hours later, whereas `Add(24*time.Hour)` reaches 11:00.
- `time.Date(2024, 3, 10, 2, 30, 0, 0, ny)` asks for a nonexistent New York
  reading; `time.Date(2024, 11, 3, 1, 30, 0, 0, ny)` asks for two possible
  instants. Go documents that its choice in either case is unspecified.
  Round-trip the chosen instant to local fields to detect a gap; a successful
  round-trip alone cannot detect a fold. For a fold, enumerate candidate
  offsets around the transition or accept an explicit offset/instant from the
  caller, then verify the selected local fields.
- Deploy `time/tzdata` or supply zone data if the runtime may lack a zoneinfo
  database. For elapsed time measurements, use the monotonic component of
  `time.Time` values obtained within the process, not serialized wall times.

## PostgreSQL

- `timestamp without time zone AT TIME ZONE 'America/New_York'` interprets
  the wall time in that zone and returns `timestamptz` (an instant).
  `timestamptz AT TIME ZONE 'America/New_York'` renders an instant as local
  wall time and returns `timestamp without time zone`. The same operator has
  opposite directions depending on the input type. Inspect operand and result
  types before composing conversions.
- Under `SET TIME ZONE 'UTC'`, `timestamp '2024-07-01 12:00' AT TIME ZONE
  'America/New_York'` displays `2024-07-01 16:00:00+00`; applying `AT TIME
  ZONE 'America/New_York'` to that `timestamptz` returns `2024-07-01 12:00:00`
  without zone information.
- `timestamptz` does not retain the original IANA zone. Session `TimeZone`
  affects its display, parsing without an explicit offset, and implicit casts
  between zoned and unzoned timestamps. `TIMESTAMP '...+02'` ignores the
  written offset because the type is already `timestamp without time zone`;
  use `TIMESTAMPTZ` when the input contains an offset.
- Match ORM column declarations to the actual PostgreSQL column type. A
  `timestamptz` column is an instant even if an ORM declaration calls it an
  unzoned timestamp; implicit casts can then depend on session `TimeZone`.
  For local date or month extraction, name the zone in the SQL expression.
  For example, `date(event_at AT TIME ZONE 'America/Los_Angeles')` uses the
  Los Angeles calendar, while `event_at::date` uses the session zone.
- For a date or local-hour filter on a `timestamptz`, convert the chosen local
  boundaries to instants and compare the original column against a half-open
  range. Test DST boundaries and session time zones; do not assume a local day
  always spans 24 hours.

Concrete examples under `SET TIME ZONE 'UTC'`:

```sql
SELECT timestamp '2024-07-01 12:00+02' AS ignored_offset;
-- 2024-07-01 12:00:00 (the +02 is ignored)
SELECT timestamptz '2024-07-01 12:00+02' AS instant;
-- 2024-07-01 10:00:00+00

SELECT timestamp '2024-03-10 02:30'
       AT TIME ZONE 'America/New_York' AS gap;
-- 2024-03-10 07:30:00+00, which displays there as 03:30 -04:00
SELECT timestamp '2024-11-03 01:30'
       AT TIME ZONE 'America/New_York' AS fold;
-- 2024-11-03 06:30:00+00 (the later, standard-time occurrence)
```

PostgreSQL resolves an invalid spring reading using the offset before the
jump and a repeated fall reading using the offset after it. This is its
documented choice, not a general validation policy. Validate civil input
before converting if the application needs to reject gaps or ask which fold.
An explicit DST abbreviation can select the earlier fold, but abbreviations
are fixed offsets and unsuitable as a replacement for an IANA zone's rules.

For elapsed and calendar arithmetic, the same `timestamptz` produces different
answers. Under `SET TIME ZONE 'America/New_York'`:

```sql
SELECT (timestamp '2024-03-09 12:00'
        AT TIME ZONE 'America/New_York')
       + interval '1 day' AS calendar_next;
-- 2024-03-10 12:00:00-04 (23 elapsed hours)
SELECT (timestamp '2024-03-09 12:00'
        AT TIME ZONE 'America/New_York')
       + interval '24 hours' AS elapsed_next;
-- 2024-03-10 13:00:00-04
```

For a New York civil-day filter on an indexed `timestamptz` column, compare
against converted midnight boundaries rather than `event_at::date` in the
session zone or a fixed 24-hour interval:

```sql
WHERE event_at >= (timestamp '2024-03-10 00:00'
                   AT TIME ZONE 'America/New_York')
  AND event_at <  (timestamp '2024-03-11 00:00'
                   AT TIME ZONE 'America/New_York')
-- UTC bounds: 2024-03-10 05:00+00 through 2024-03-11 04:00+00
```

## Cases to check in a change

- A weekly local rule whose occurrence has a different weekday in UTC;
  search bounds on either side of a DST transition, including the first local
  hour after the jump. Verify all overlapping occurrences are generated.
- An instant just after UTC midnight but still on the previous local date or
  month; verify calendar grouping and display use the intended zone.
- Spring-forward and fall-back endpoints, with the same named `tzinfo` and
  with one endpoint re-parsed from an offset-bearing string. Verify elapsed
  duration against UTC subtraction, not only against a local comparison.
- A calendar-month anniversary exactly at its boundary and slightly short.
  Verify the short case fails without an invented grace period; separately
  verify elapsed durations across both transitions.
- A UTC instant passed through each storage adapter and loaded with a
  different host timezone. Verify the instant survives, and verify parsing an
  input offset does not overwrite it.
- PostgreSQL column type and ORM type agree. Check a local-calendar query
  under two session `TimeZone` settings and verify it uses the requested
  named zone, including at a local month boundary.

## References

- Python: <https://docs.python.org/3/library/datetime.html> and
  <https://docs.python.org/3/library/zoneinfo.html>
- Python arithmetic:
  <https://blog.ganssle.io/articles/2018/02/aware-datetime-arithmetic.html>
- pandas:
  <https://pandas.pydata.org/docs/user_guide/timeseries.html#time-zone-handling>
- pandas localization options:
  <https://pandas.pydata.org/docs/reference/api/pandas.Series.tz_localize.html>
- Legacy `pytz`:
  <https://blog.ganssle.io/articles/2018/03/pytz-fastest-footgun.html>
- Python epoch trap:
  <https://nerderati.com/a-python-epoch-timestamp-timezone-trap/>
- Historical Python advice:
  <https://yongweiwu.wordpress.com/2019/09/01/time-zones-in-python/>
- pandas article:
  <https://medium.com/@ThinkingLoop/hidden-timezone-issues-pandas-timestamp-edge-cases-and-dst-gotchas-08eeab53e692>
- Python article:
  <https://python.plainenglish.io/i-struggled-with-python-time-zones-until-i-learned-this-trick-a114d725786f>
- Rust: <https://docs.rs/chrono/latest/chrono/offset/enum.LocalResult.html>
  and <https://docs.rs/time/latest/time/struct.OffsetDateTime.html>
- Go: <https://pkg.go.dev/time> and <https://pkg.go.dev/time/tzdata>
- PostgreSQL:
  <https://www.postgresql.org/docs/current/functions-datetime.html#FUNCTIONS-DATETIME-ZONECONVERT>
  and <https://www.postgresql.org/docs/current/datatype-datetime.html>
- PostgreSQL gaps and folds:
  <https://www.postgresql.org/docs/current/datetime-invalid-input.html>
