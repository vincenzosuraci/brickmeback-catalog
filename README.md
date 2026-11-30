# BrickMeBack catalog

Offline catalog (official LEGO sets, their pieces and colors) used by the BrickMeBack app.
It is rebuilt every month by GitHub Actions from the [Rebrickable](https://rebrickable.com)
CSV downloads and published as the assets of the latest release:

- `catalog.sqlite.gz` — gzipped SQLite database
- `catalog.json` — build date, size and SHA-256, read by the app to know when to update

Data source: **Rebrickable** — thanks! LEGO® is a trademark of the LEGO Group, which does not
sponsor, authorize or endorse this project.

To rebuild by hand: *Actions › Build catalog › Run workflow*.
