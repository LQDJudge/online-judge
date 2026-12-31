# Seasonal themes

Set `ACTIVE_SEASON` in `judge/utils/theme.py` to `"christmas"`, `"new_year"` or
`None`. Restart web workers after changing it. The switch is manual. The
navbar button only changes the current session. Users keep their saved
wallpapers and effects. Old tabs should reload after a seasonal change.

Christmas uses the Giáng Sinh sample and Snow. New Year uses the Happy
New Year sample and Fireflies. Both wallpapers live in media storage.
Before activating a season, confirm that the corresponding shared
Background row and the original image exist. The image path must match
`sample_backgrounds/` plus the filename in `SEASONS`. A gallery rename
only changes the display name. If a sample is absent from the gallery,
the greeting and effects still work.

For the next New Year, upload the new artwork through Sample Backgrounds,
check its stored filename, and update `NEW_YEAR` and the filename in
`SEASONS` as needed. Keep previous samples for users who selected them.
Publish the compiled translations and static assets. Verify the sample
thumbnail, toggle, and saved-theme restoration in light and dark mode.
No gallery reimport or schema migration is needed.

Set `ACTIVE_SEASON = None` to end the event without deleting any samples.
