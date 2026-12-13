# yt-to-podcast

Turn YouTube channels, playlists and single videos into private podcasts.

A scheduled GitHub Action downloads the audio, tags it (title, channel, date, cover) and
uploads it as `.m4a` to **your own cloud storage**: pCloud, Dropbox, Google Drive, OneDrive,
S3, or any of the [70+ rclone backends](https://rclone.org/overview/). Nothing is published:
what you download stays between your private repo and your storage.

```
YouTube ──► GitHub Action (private repo) ──► your cloud ──► phone sync ──► AntennaPod
                                              Podcasts/
                                                YouTube Inbox/   = one podcast
                                                Veritasium/      = another podcast
```

## Setup

1. **Create your private copy.** Click *Use this template* → *Create a new repository* and
   choose **Private**. The workflow refuses to run in a public repository, since its logs
   would show what you download.

2. **Configure storage.** Install [rclone](https://rclone.org/install/) on your computer and
   run `rclone config` to add a remote (e.g. named `pcloud`). Then copy the remote's section
   of the config file (`rclone config file` shows where it is) into the repository secret
   **`RCLONE_CONFIG`**:

   ```ini
   [pcloud]
   type = pcloud
   hostname = eapi.pcloud.com
   token = {"access_token":"...","token_type":"bearer","expiry":"0001-01-01T00:00:00Z"}
   ```

3. **Set repository variables** (*Settings → Secrets and variables → Actions → Variables*):

   | Variable | Example | |
   |---|---|---|
   | `YT2POD_ENABLED` | `true` | required, enables the workflow |
   | `YT2POD_REMOTE` | `pcloud:Podcasts` | required, destination folder |
   | `YT2POD_RUNNER` | `self-hosted` | optional, see *Blocked by YouTube* |

4. **Choose what to follow** in [`podcasts.yaml`](podcasts.yaml). Each feed is one folder,
   so one podcast. A feed can follow one channel or merge several channels and playlists.

5. **On the phone** (Android):
   - Sync the remote folder to phone storage, download only, e.g. with
     [FolderSync](https://play.google.com/store/apps/details?id=dk.tacit.android.foldersync.lite)
     (supports pCloud, Dropbox, Google Drive, OneDrive…). Mirror deletions so old
     episodes disappear.
   - In [AntennaPod](https://antennapod.org): *Add podcast → Add local folder*, once per
     feed folder.

## Usage

- **Automatic:** every 4 hours, the newest videos (`lookback`) of each source are fetched.
  Edit the `cron` line in the workflow to change that.
- **Single video:** *Actions → yt-to-podcast → Run workflow*, paste a URL, pick a feed
  (`inbox` by default). This works from the GitHub mobile app too.
- **Local run:** `YT2POD_REMOTE=pcloud:Podcasts uv run yt2pod.py --add <url>`
  (needs `uv`, `ffmpeg`, `rclone`, and `deno` for YouTube).

Episodes beyond `max_episodes` per feed are deleted from the storage. State lives in
`<remote>/.yt2pod/state.json`.

## Who can trigger it

- The repository is private: only you (and collaborators you add) can see it or start runs.
- Manual runs are further restricted to the repository owner.
- The workflow is opt-in (`YT2POD_ENABLED`), so it never runs in the public template.

## Blocked by YouTube

YouTube sometimes refuses downloads from datacenter IPs such as GitHub's runners
("Sign in to confirm you're not a bot"). The run then fails with that message. Options:

1. **Self-hosted runner** (best): register your own computer as a runner
   (*Settings → Actions → Runners*) and set `YT2POD_RUNNER=self-hosted`. It needs `ffmpeg`,
   `rclone`, `uv` and `deno`. Downloads then come from your home IP.
2. **Cookies:** export YouTube cookies in Netscape format and store them in the secret
   `YT_COOKIES`. Use a throwaway Google account, never your main one.

## Disclaimer

For personal, private listening only. Respect YouTube's terms and creators' rights.
