# YT Playlist → Mister Download Manager

Cross-platform PyQt6 app that lists a YouTube playlist with `yt-dlp` metadata and
downloads the selected videos through **Mister Download Manager** (MDM) for
multi-connection transfers.

## Requirements

- Python 3.10+
- `pip install -r requirements.txt`
- `certifi` is installed by the requirements file: pip's `yt-dlp` wheel does
  not pull it in, and HTTPS requests fail with `CERTIFICATE_VERIFY_FAILED`
  without it.
- A headless MDM engine. This project ships one in `engine/`:
  - `engine/mdm-video-engine.exe` is already built for Windows x64.
  - It is a small launcher around MDM's `mdm-cli`, built from MDM source.
- A separately installed Mister Download Manager is optional if the bundled
  engine is present: <https://github.com/anefzaoui/misterdownloadmanager/releases>
  - Windows installer locations are auto-detected
    (`%LOCALAPPDATA%\Programs\Mister Download Manager\` and
    `%ProgramFiles%\Mister Download Manager\`).
  - Linux/macOS installers ship `misterdownloadmanager-cli` the same way.
  - Without the bundled engine or an installed MDM, the app falls back to
    yt-dlp's native downloader (slower).
- `ffmpeg` is required for the native engine (merging separate video+audio
  streams and audio conversion). The app auto-detects PATH, a local
  `bin\ffmpeg.exe`, and WinGet/Homebrew locations.
  Windows: `winget install Gyan.FFmpeg`.
- A JavaScript runtime (Deno, Node, Bun or QuickJS) is recommended for the
  native engine: yt-dlp uses it to expose the full set of YouTube formats. The
  Windows installer bundles Deno.
- `yt-dlp` and `ffmpeg` must be visible to the engine. The app adds Python's
  `Scripts` folder and its detected ffmpeg folder to the child process PATH.
  The Windows installer bundles both; source runs need them on PATH or in
  `bin/`.
- The music player uses `numpy` and `tinytag` (installed by the requirements
  file), QtMultimedia from PyQt6, and ffmpeg for decoding.

## Run

```bat
py -m pip install -r requirements.txt
py main.py
```

On Linux/macOS use `python3 main.py`.

## Windows installer

Download `YTPlaylistMDM-Setup-<version>.exe` from the releases page and run it.
It installs per-user under `%LOCALAPPDATA%\Programs\YT Playlist MDM`; Python is
not required. The installer bundles the MDM engine, ffmpeg/ffprobe, yt-dlp,
Deno, and the browser extension folder. You can choose whether the app starts
when you sign in.

## Using it

1. Paste a playlist (or single video) URL and press **Fetch**.
2. Choose a quality in the top bar. The choice applies to the next batch and is
   saved as the default.
3. Tick the videos you want (or **Select All**) and press **Download Selected**.
4. Watch per-row status, percentage, speed and ETA.
5. **Open Folder** reveals the playlist folder.

Songs that were downloaded before are detected when the playlist loads: they
are shown as **Completed**, unticked, and **Download Selected** skips them.
The check covers the current playlist folder and every other playlist folder
under the download folder. It looks at the app's per-folder download archives
and at the media files already present (recognised by their `[video-id]`
suffix), so files downloaded before the archive existed are found too.
Deleting the file, or switching the check off in Settings, makes a song
eligible again.

Video presets cap the height at 1080p, 720p, 360p, 240p or 144p. A request for
280p is treated as 240p, since YouTube's practical ladder does not offer 280p.
Audio presets are Original, MP3 320, Opus and FLAC.

## Music player

The **Music** tab is a complete player for the files you download and for your
own music folders. It scans the download folder automatically and can add any
number of extra folders with **+ Folder**. The optional **Include videos**
setting adds downloaded video files to the library too.

- Search, sort and play tracks; double-click a row to play it.
- Create playlists, mark favorites, and import or export M3U files.
- The player bar has previous/play/next, seek, volume, playback speed,
  shuffle, repeat, a sleep timer, the play queue, an equalizer and a mini
  player.
- Media keys and the notification-area menu control playback while the window
  is hidden.
- Crossfade, gapless playback, ReplayGain and online artwork lookup are in
  **Settings → Music player**.
- Playback state, queue, volume, speed, EQ and the last position are restored
  on the next start.
- Music files are decoded through the bundled ffmpeg, so MP3, M4A/AAC, FLAC,
  Opus, Ogg, WAV and the other common formats work without extra codecs.

Music library data is stored under the app config folder as
`music_library.json`, `music_player.json` and `music_covers/`. New downloads
appear after the automatic rescan, or immediately with **Scan**.

## Browser extension

The installer includes a sideloaded Manifest V3 extension for Brave and other
Chromium browsers. It adds a download/fetch panel to YouTube playlist pages and
a toolbar popup. To install it:

1. Open `brave://extensions` and enable **Developer mode**.
2. Click **Load unpacked** and select
   `%LOCALAPPDATA%\Programs\YT Playlist MDM\extension` (or the `extension`
   folder in a source checkout).
3. Pin **YT Playlist MDM** to the toolbar.

The extension ID is pinned to `lnfcgakdimjhmckikefcpcaogfeffmei`, and the app
accepts bridge requests only from that origin. See `extension/README.md` for
usage and troubleshooting.

## Mister Download Manager integration

MDM is used through its documented headless CLI, **not** yt-dlp's
`--external-downloader` flag (yt-dlp only accepts
aria2c/axel/curl/wget/httpie/ffmpeg there and rejects unknown executables).

The app detects, in order:

1. The path saved in Settings.
2. The bundled `engine/mdm-video-engine.exe`.
3. An installed MDM CLI or app.
4. yt-dlp's native downloader as a fallback.

Three engines, switchable in Settings:

- **MDM video-get (default)** – `--json video-get URL -f FMT -o DIR -c N`.
  MDM resolves the media, downloads each stream with N connections, merges
  audio/video and reports JSON progress. Most robust.
- **MDM direct URL (experimental)** – the app resolves a single-file media URL
  with yt-dlp, then runs `--json get URL -o FILE -c N -H ...`.
  Raw segmented transfer; HLS/DASH and expiring YouTube URLs are not supported
  here, and YouTube often has no combined single file. Direct mode only supports
  **Audio only (Original)**; it cannot convert to MP3, Opus or FLAC.
- **yt-dlp built-in** – yt-dlp downloads directly (one connection per video,
  slower). Useful for private videos with cookies, or when MDM is unavailable.
  Without ffmpeg it can only download combined video formats, and audio
  conversion is disabled.

If the engine and installed MDM are missing or fail validation, the app switches
to the yt-dlp engine automatically and shows a warning banner.

### Changing the MDM path manually

Auto-detection covers the bundled engine, standard installer locations, PATH,
portable folders and AppImage names. If your install is elsewhere:
**Settings → Mister Download Manager CLI → Browse…**, pick
`mdm-video-engine.exe`, `misterdownloadmanager-cli.exe` or
`misterdownloadmanager.exe`; the app finds the sibling CLI or uses `--cli`, then
press **Validate**.

You can also edit `%APPDATA%\YTPlaylistMDM\config.json` (Windows),
`~/Library/Application Support/YTPlaylistMDM/config.json` (macOS),
`~/.config/YTPlaylistMDM/config.json` (Linux) and set `"mdm_cli"` to the full
path.

## Building the bundled engine

The checked-in Windows binary was built from MDM commit
`9eac50c6a9205bcfcf741b58a439aed8fee75f11`. To rebuild it:

```powershell
.\engine\build-engine.ps1
```

The script copies `engine/src/mdm-video-engine.rs` into an MDM checkout as
`crates/cli/src/bin/mdm-video-engine.rs`, runs:

```powershell
cargo build --release -p mdm-cli --bin mdm-video-engine
```

then copies the executable, `LICENSE` and build metadata into `engine/`.
Use `-MdmSource <path>` if the MDM checkout is not the sibling
`..\misterdownloadmanager` folder. See `engine/README.md` for toolchain details.

## Building the Windows installer

Stage the runtime helpers and build the app plus installer:

```powershell
.\tools\fetch-helpers.ps1
.\build.ps1
```

`fetch-helpers.ps1` downloads yt-dlp, Deno and FFmpeg into `bin/` (or pass
`-FfmpegBin <path>` to reuse a local FFmpeg build). `build.ps1` runs
PyInstaller, writes the extension zip, and calls Inno Setup. Outputs land in
`release/`:

- `YTPlaylistMDM-Setup-<version>.exe`
- `YTPlaylistMDM-extension-<version>.zip`

`bin/`, `dist/`, `build/`, and `release/` are build artifacts and are ignored by
git.

## Notes

- Concurrency defaults to 2 videos at once; MDM uses 8 connections per video
  (`-c`, up to 128). Sequential is often enough because of `-c`.
- Cancelled/failed MDM downloads keep their `.mdm.json` sidecar so MDM can resume.
- Private/age-restricted videos may need cookies: set `cookies_from_browser` in
  Settings (e.g. `chrome`, `firefox`, `chrome:Profile 1`). Cookies are used for
  metadata and by the native/direct engines; MDM video-get uses its own setup.
  If the browser locks its cookie database (Windows), the app automatically
  retries without cookies and says so in the status bar; close the browser to
  use cookies.
- Audio conversion is done by MDM video-get or by yt-dlp + ffmpeg in native
  mode. Direct mode rejects MP3, Opus and FLAC.
- Native mode without ffmpeg cannot merge separate streams, so most YouTube
  videos fail; the app warns before starting. Install ffmpeg
  (`winget install Gyan.FFmpeg`) or use the video-get engine.
- The music player decodes audio with ffmpeg and applies EQ, ReplayGain,
  crossfade and gapless playback in-process. Crossfade is off by default;
  gapless playback is on.
- Music scans run in the background, so a large folder does not freeze the
  window. Cancel a scan from the Music tab at any time.

## License

Downloading from YouTube conflicts with its Terms of Service; use this tool for
personal use at your own responsibility.

YT Playlist MDM is distributed under GPL-3.0-or-later. The bundled engine is
built from Mister Download Manager and is also GPL-3.0-or-later. See
`engine/LICENSE` and `engine/BUILD.txt`.

The Windows build also bundles yt-dlp (Unlicense), FFmpeg (GPL-3.0-or-later),
Deno (MIT), certifi (MPL-2.0), numpy (BSD-3-Clause), tinytag (MIT),
Python (PSF-2.0), PyQt6/Qt (GPL-3.0/LGPL-3.0), and PyInstaller bootloader
code. See `THIRD-PARTY-NOTICES.txt` for details and source links.
