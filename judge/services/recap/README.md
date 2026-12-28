# Annual recap capture

Run the Django management command from the site checkout after the last contest
has settled. Verify rejudges, rating updates, moderation and publication
changes have finished. The scan uses multiple short reads. A cutoff selects
event times and cannot reconstruct earlier permissions or content versions.
Rebuild if source records changed during capture.

    python3 manage.py recap generate --year 2026 --cutoff 2026-12-31T00:00:00+07:00
    python3 manage.py recap validate 17

The example includes December 30 and excludes December 31. Omitted offsets use
Vietnam time. Future cutoffs are rejected. Replace example IDs with the IDs
from the reports. Generation creates an unpublished edition, writes batches
and verifies the roster. After a failure, rerun generation under a new ID.
Do not repair snapshot JSON in place.

Generation finds first-time Grandmasters from rating history and records
each eligible profile's peak in public rated contests during the recap window.
Compare `first_grandmasters` and `named_grandmasters` in the report. The page
resolves current public usernames and skips hidden or inactive profiles.
If no names can be shown, the slide displays the total.

The course slide uses the five official launch posts for dates. Check the
post-to-course mapping in `context.py` when changing the lineup. Each public
course links to its current slug. Restricted courses have plain labels.

Record the code revision, cutoff, run time, reports and any failures together.
Review unassigned characters, unusual changes in participation and restricted
examples before release. A small local sample may leave many characters empty.
Validation checks stored values. Current permission checks and authorization
of poster metrics must also happen in the reader before enabling the page.

    python3 manage.py recap publish 17
    python3 manage.py recap publish 18 --replace 17
    python3 manage.py recap publish 17 --replace 18
    python3 manage.py recap hide 17

These examples activate a first edition, replace it, restore the earlier edition
and finally hide it. Only run the intended operation. If another operator changed
the live edition, check the current ID before retrying. Hiding retains the data.

## Media

The default media store must contain the following paths before publication.
The 2026 files are already in R2 under the storage prefix `media/`.

- `recap/2026/backgrounds/<scene>.webp` for chapter scenes and `lqdgate`
- `recap/2026/characters/<portrait>.webp` for the values in `PORTRAITS`
- `recap/2026/audio/moonlit-smooth.mp3`

Keep browser GET access enabled for the site origin in the bucket CORS rules.
The player uses one-hour signed GET URLs to avoid CDN challenges. Reload an
old tab to refresh expired URLs. Verify audio seeking and PNG export on the
release origin. For filesystem storage put the same paths under `MEDIA_ROOT`.
Fonts, SVGs, styles and scripts are deployed by `collectstatic`.

## In-app launch notification

Publication does not send notifications. Preview the count for the live edition
before sending. Replace 17 with the current edition ID.

    python3 manage.py recap notify 17
    python3 manage.py recap notify 17 --send

Only active accounts with personal snapshots qualify. Existing notifications
for the year are skipped, including read ones from a previous edition.
After hiding Wrapped the inbox shows a closing message without a link.

## Data boundaries

- A snapshot belongs to one profile. An idle profile has no personal row.
  Read the current session profile only. Never serve either JSON document raw.
- Personal coding totals can include earlier group work. Recheck all referenced
  sources and current visibility before showing details. Omit uncertain claims.
- Disqualifications can still have recorded ratings and real participation.
  A negative result is never a best finish. Quiz retries do not claim score
  improvements across unversioned assessments.
- Character precedence stays internal. Cards show up to two personal totals.
  Counts can include group and course activity. Never export private titles,
  links, answers, scores, standings or participant identities. Recheck public
  sources for difficulty, tags, rating, rankings and audience metrics.
- Regenerate any preview snapshots made before the card metric changes.
  The updated numeric keys are validated during generation and rendering.
