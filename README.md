# GuiDrive

Use your Google Drive as an ordinary folder on Linux. GuiDrive is a small
GTK 4 / libadwaita app: sign in with Google, flip **Connected**, and your
Drive appears at `~/GoogleDrive` in every file manager, editor and terminal.

* **Virtual files.** Nothing is downloaded up front. Folders are listed on demand.
  File contents are fetched in 8 MiB chunks only when an app reads them, so
  you can seek around a 4 GB video without downloading all of it.
* **Offline cache.** Data you have read is kept in `~/.cache/guidrive`, up to a
  size limit you set, so files you open again load instantly.
* **Read and write.** Create, edit, rename, move and delete files and folders.
  Edits are uploaded when the file is closed. Deleting moves items to the Drive trash.
* **Fast copying and moving.** New files, renames and moves happen on your computer
  instantly. Uploads and changes reach Google Drive in the background, in order,
  so copying a folder of hundreds of files finishes at disk speed. The tray icon shows
  what is still on its way. Files still waiting are recorded on disk, so after a logout,
  crash or power cut the uploads continue at the next start.
* **Stays in sync.** Changes made on other devices appear within about 30 s,
  through the Drive changes feed.
* **Shared with me and Shared drives** appear as folders at the top level ("Shared drives" only if your account has any). You can turn them off.
* **Safe saving.** Office and editor lock and temp files stay on your computer. When an
  app saves by writing a temp file and renaming it over the original, the new
  content goes into the *same* Drive file, so sharing links and version history are kept.
* **Conflict protection.** If a file was changed on another device while you were editing
  it, your version is saved as `name (conflicted copy …)` instead of overwriting it.
* **Starts at login.** Turn on **Start at login** and your Drive connects by itself
  when you log in, with the tray icon, even if the keyring or Wi-Fi take a moment.
* **Tray icon and notifications.** A system tray icon shows whether Drive is up to
  date, syncing, offline or has a problem. Click it to open the folder. Right-click for
  a menu with Settings and Disconnect. Problems also appear as desktop notifications.
  The icon works with KDE Plasma, Waybar and other StatusNotifierItem trays. On GNOME
  it needs the AppIndicator extension.
* **Keep offline.** Choose folders whose files are always downloaded and kept up
  to date, so they open instantly and work without internet. GuiDrive also
  remembers your folder structure, so it **starts even without a connection** and
  everything already downloaded keeps working. Folder listings you have seen
  stay browsable offline.
* **Upload progress.** Large uploads show a percentage and size in the app and the
  tray icon's tooltip and menu.
* **Trash folder.** Your Drive trash appears as `Trash`. Move an item out of it to
  restore it, or delete it there to remove it permanently. Moving something into
  `Trash` trashes it. You can turn the folder off.
* **Works with your file manager's trash.** Pressing Delete in Dolphin, Nautilus and
  others puts the item in Google Drive's trash, and restoring it from the file
  manager's trash restores it on Drive. Emptying the file manager's trash leaves items
  in Google Drive's trash, which Google empties after 30 days.
* **Google Docs, Sheets and Slides** appear as small `.gdoc.html`-style links that
  open in the browser, or, if you prefer, as read-only `.docx/.xlsx/.pptx` or
  `.odt/.ods/.odp` exports.
* **Secure sign-in.** OAuth 2.0 with PKCE in your own browser. The token is kept in the
  system keyring (GNOME Keyring / KWallet via Secret Service).

## Install (Arch Linux)

### Option 1: ready-made package (easiest)

Download the latest release, then install it. Pacman fetches all the
dependencies from the official repos:

```sh
curl -LO https://github.com/IAmCainey/GuiDrive/releases/download/v0.5.2/guidrive-0.5.2-1-any.pkg.tar.zst
sudo pacman -U guidrive-0.5.2-1-any.pkg.tar.zst
```

Then open **GuiDrive** from your app menu. New versions are published on the
[Releases page](https://github.com/IAmCainey/GuiDrive/releases). Install them the
same way, using the new file's name.

> Use the two steps above rather than `pacman -U <url>`. Given a URL, pacman also
> looks for a signature file, which GuiDrive releases don't have, and reports a 404 error.

### Option 2: build the package yourself

```sh
git clone https://github.com/IAmCainey/GuiDrive
cd GuiDrive/packaging
makepkg -si
```

`makepkg` downloads the tagged release, checks its checksum, builds the package
and installs it with its dependencies.

### Option 3: AUR (coming soon)

GuiDrive will be available as `guidrive` on the AUR once new account registration
reopens there: `yay -S guidrive`.

### Uninstall

```sh
sudo pacman -R guidrive
```

Sign out in the app first if you also want to revoke GuiDrive's access to your
Google account and delete its cache.

### Run from source

```sh
python -m guidrive          # the app
python -m guidrive.mount    # mount without the GUI (after signing in once)
```

## Signing in

Click **Sign in with Google**, choose your account in the browser and allow
access to Google Drive. That's all. GuiDrive ships with its own Google OAuth
client (`guidrive/oauth_client.py`).

### Using your own Google API client (optional)

Anyone can use their own client instead. You might want to if you build GuiDrive
yourself, or to avoid the shared client's limits:

1. Open <https://console.cloud.google.com/>, create a project, and enable the
   **Google Drive API** (APIs & Services → Library).
2. **Google Auth Platform → Branding:** fill in an app name and your email.
   **Audience:** choose *External*, then click **Publish app**. While a client is
   in *Testing*, Google signs users out every 7 days.
3. **Clients → Create client → Desktop app.** Copy the client ID and secret.
4. On GuiDrive's sign-in page, click **Advanced options**, paste both, and sign in.
   You can also set `GUIDRIVE_CLIENT_ID` / `GUIDRIVE_CLIENT_SECRET` in the environment.

### Distributing a shared client publicly

The full-Drive scope (`https://www.googleapis.com/auth/drive`) is a Google
**restricted** scope. A client shared by many users must pass Google’s OAuth
verification and an annual third-party security assessment (CASA). Until it does,
the client is limited to 100 users and shows the unverified-app warning.
Most open-source Drive tools (for example rclone) ask each user to create their
own client, as described above, and GuiDrive supports that out of the box.

## How it works

```
 GUI (gui.py)  ── sign-in (auth.py) ──► keyring
      │ starts / stops
      ▼
 guidrive-mount (mount.py) ── FUSE (fs.py, mfusepy/libfuse3) ── Drive REST v3 (drive.py)
                                     │
                                     └── chunk cache: ~/.cache/guidrive/content
```

The mount runs as a separate process. It keeps running after you close the window,
and it can be started at login (the **Start at login** switch, or
`systemctl --user enable --now guidrive-mount`). At login it waits for your keyring
to unlock and for the internet, then connects and shows the tray icon. Logs are written to
`~/.local/state/guidrive/mount.log`.

## Limitations

* Edits are uploaded when a file is closed.
* Google Docs files cannot be edited through the folder. Exports are read-only.
  Google limits exports to 10 MB, and an exported file shows a size of 0 until it is first opened.
* A file opened for writing is downloaded in full first.
* Items in *Shared with me* can be read and edited, but not moved out of that folder.

## Development

```sh
python -m venv --system-site-packages .venv
.venv/bin/pip install mfusepy pytest
.venv/bin/python -m pytest tests     # mounts a real FUSE fs backed by an in-memory fake Drive
```

## Support and privacy

* Bugs and questions: <https://github.com/IAmCainey/GuiDrive/issues>. Please
  include the relevant lines from `~/.local/state/guidrive/mount.log`.
* GuiDrive has no servers and collects no data. See [PRIVACY.md](PRIVACY.md).

## License

MIT © IAmCainey
