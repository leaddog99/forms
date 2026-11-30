# Brief for a DPI session on BAILEY: put DPI's backup on the shared Google sign-in

Written 2026-11-30 from the recipes-app (BCC) session on MARLEY_SVR, at the curator's
request. BCC moves from MARLEY_SVR to BAILEY this afternoon. This is the one change
that has to happen on DPI's side first. It is small: one section of one config file,
then a test of DPI's own backup.

## The problem

BAILEY's `C:\Users\john\AppData\Roaming\rclone\rclone.conf` has one `[gdrive]` section.
It is DPI's, and it uses rclone's built-in shared Google client (the `client_id` line
is empty). BCC's backup also names its remote `gdrive`, but BCC signs in with its own
Google client, the one in MARLEY_SVR's `rclone.conf`.

Both remotes use the `drive.file` scope. Under that scope a sign-in can see only the
files that same client created. So once BCC runs on BAILEY with DPI's `[gdrive]`, BCC
cannot see its own `BCC-Backups` folder on Google Drive: its nightly upload starts a
second, empty folder of the same name and its morning check fails.

## The decision already taken

Curator, 2026-11-29: one sign-in for both apps. DPI moves onto BCC's own Google client
under the one `[gdrive]` name. Same Google account, one client. This also takes DPI off
rclone's shared client, which is rate-limited and due to be retired.

## What to do

1. Save a copy of BAILEY's `rclone.conf` beside it (for example `rclone.conf.before-shared-signin`).
2. Replace the whole `[gdrive]` section in BAILEY's `rclone.conf` with the `[gdrive]`
   section from MARLEY_SVR's `rclone.conf`. Leave `[bailey]` as it is. BAILEY can read
   the source file over SSH: `ssh johnlandry@192.168.1.196` (key login works), file
   `C:\Users\john\AppData\Roaming\rclone\rclone.conf`. The section holds a client secret
   and a sign-in token: copy it file to file, do not print it, and do not put it in a
   log, a commit or `dpi-state.md`.
3. Prove the sign-in works from BAILEY:
   `C:\Users\john\bin\rclone.exe lsd gdrive:` should list `BCC-Backups`.
4. Run DPI's cloud step by hand (line 43 of `dpi_backup_scheduled.bat`), then
   `scripts\backup_check.py`, and read `backup.log`.

## What to expect, so it is not mistaken for a fault

- `gdrive:DPI-Backups/dpi` will look EMPTY to the new sign-in, because the old dumps
  were made by the other client. The first run uploads the last 14 days again from
  `\\Adam\tbotb\Backups\dpi` into a new `DPI-Backups` folder. Google Drive will then
  show two folders named `DPI-Backups`; the older one is the old client's and can be
  deleted by hand in the Drive web page once the new one is confirmed.
- DPI's morning check (`CLOUD = "gdrive:DPI-Backups/dpi"` in `scripts\backup_check.py`)
  passes once that first upload has run.
- Nothing in DPI's code changes. The remote keeps the name `gdrive`.

## What not to do

- Do not sign in again in a browser to make a new token unless the copy fails; the
  copied token is valid on both machines at once.
- Do not rename the remote or add a second one (`gdrive-bcc` was the rejected option).
- Do not touch BCC's files under `C:\Users\john\PycharmProjects\forms` on BAILEY.

## When it is done

Record it in `dpi-state.md` and in the backup paragraph of DPI's `CLAUDE.md` (the
`[gdrive]` remote is now BCC's own Google client, shared by both apps). Tell the
curator, who will tell the BCC session; the flip's step 11 (BCC's first backup run on
BAILEY) depends on it.

If the copy cannot be made to work, say so and stop. BCC will then flip without an
off-site copy for a night, with an alert showing, and the sign-in is sorted afterwards.
