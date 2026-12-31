# Seasonal themes

Set `ACTIVE_SEASON` in `judge/utils/theme.py` to `"christmas"`, `"new_year"` or
`None`. Restart web workers after changing it. The switch is manual. The
navbar button only changes the current session. Users keep their saved
wallpapers and effects. Old tabs should reload after a seasonal change.

Christmas uses the existing Giáng Sinh sample and Snow. New Year uses
Fireflies and a bundled wallpaper. Before serving a new New Year release,
publish the compiled translations and static files and run the following
command with the target database and media storage configured.

```sh
python3 manage.py install_new_year_background
```

This installs one shared gallery entry, checks for conflicting files and
preserves existing names and selections on repeat runs. It does not scan
the media bucket. No gallery reimport or new migration is needed. Verify
the sample thumbnail, toggle, and saved-theme restoration in both modes.
If the sample is missing, the site still shows the celebration and effects.

For the next New Year, change `NEW_YEAR` and add the matching
`Happy_New_Year_YYYY.png` here with the new year in the artwork. Keep
previously installed samples in media for users who selected them.
Set `ACTIVE_SEASON = None` to end the event without deleting any samples.
