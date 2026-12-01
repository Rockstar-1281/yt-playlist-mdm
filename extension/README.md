# YT Playlist MDM browser extension

Sideloaded Manifest V3 extension for Brave (and other Chromium browsers). It
sends the YouTube playlist or video you are looking at to the desktop app.

## What it does

- Adds a small **Download / Fetch** panel to YouTube playlist pages.
- The toolbar popup can send the current tab's playlist or video.
- Uses a pinned extension ID so the desktop app can trust only this extension.
- Talks to the app over loopback only (`http://127.0.0.1:8765-8775`).
- Never sends your browsing data anywhere else.

## Install in Brave

1. Install and start **YT Playlist MDM**. The app runs in the notification area;
   closing the window keeps it running by default.
2. Open `brave://extensions`.
3. Turn on **Developer mode** (top right).
4. Click **Load unpacked**.
5. Select this `extension` folder:
   - installed app: `%LOCALAPPDATA%\Programs\YT Playlist MDM\extension`
   - source checkout: the `extension` folder in this repository
6. Pin **YT Playlist MDM** to the toolbar.

The extension ID is fixed to:

```text
lnfcgakdimjhmckikefcpcaogfeffmei
```

Do not regenerate the key unless you also update `EXTENSION_ID` in
`browser_bridge.py` and the origin allowlist in `main.py`.

## Use

- On a YouTube playlist page, open the panel at the bottom-right:
  - **Download** sends the playlist and starts downloading with the current
    quality preset.
  - **Fetch** only loads the track list in the app.
  - The quality picker applies to the next batch.
- Or click the toolbar icon and use **Fetch playlist** / **Download playlist**.
- If the app asks first (Settings → Browser extension), confirm the track count
  before the download starts.

## Troubleshooting

- **"App not running"**: start YT Playlist MDM and check the tray icon.
- **"No response"**: make sure the app is not blocked by a firewall. The bridge
  listens only on `127.0.0.1` ports `8765-8775`.
- **Extension reloaded and stopped working**: reload the extension in
  `brave://extensions`, then refresh the YouTube tab.
- **Wrong extension ID**: load the folder that contains this README and
  `manifest.json`; do not copy only some files.
- **Downloads start in the app but not in the browser**: that is expected; the
  app owns the download queue and progress.

## Privacy and security

- The bridge binds to loopback and accepts download requests only from the
  pinned extension origin.
- Other web pages cannot drive the app, even if they can reach localhost.
- The extension has no analytics and no remote server.

## Development

The manifest contains a public key. The matching private key is kept outside
this repository at `%APPDATA%\YTPlaylistMDM\extension-key.pem`. Back it up; if
it is lost, the extension ID changes and the app must be updated.

Generate a new key pair with OpenSSL:

```powershell
& "C:\Program Files\Git\usr\bin\openssl.exe" genpkey -algorithm RSA `
  -pkeyopt rsa_keygen_bits:2048 -out "$env:APPDATA\YTPlaylistMDM\extension-key.pem"
& "C:\Program Files\Git\usr\bin\openssl.exe" rsa -in "$env:APPDATA\YTPlaylistMDM\extension-key.pem" `
  -pubout -outform DER -out "$env:TEMP\extension-key.der"
[Convert]::ToBase64String([IO.File]::ReadAllBytes("$env:TEMP\extension-key.der"))
```

Put the base64 output in `manifest.json` as `"key"`, compute the ID, and update
`EXTENSION_ID` in `browser_bridge.py`.
