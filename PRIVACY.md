# GuiDrive Privacy Policy

*Last updated: 6 December 2026*

GuiDrive is an open-source desktop app for Linux that shows your Google Drive as
a folder on your computer. This policy explains what happens to your data.

## The short version

GuiDrive has **no servers**. Your files and your Google account information go
only between your own computer and Google. The GuiDrive developer never receives,
sees, stores or shares any of your data.

## What GuiDrive accesses

When you sign in, you grant GuiDrive access to your Google Drive
(`https://www.googleapis.com/auth/drive`). GuiDrive uses this access only to:

* list your files and folders, and those shared with you, so they appear in the folder;
* download file contents when an app on your computer opens them;
* upload, rename, move and trash files when you make those changes in the folder;
* show your account name, email address and storage usage in the app.

GuiDrive does not use your data for advertising, analytics, profiling or AI
training, and does not transfer it to anyone.

## What is stored on your computer

* **Sign-in token:** kept in your system keyring (GNOME Keyring, KWallet or another
  Secret Service provider). If no keyring is available, it is kept in a file
  readable only by your user account (`~/.config/guidrive/token.json`).
* **Cached file contents:** kept in `~/.cache/guidrive` so files open quickly and
  work offline. You can clear the cache in the app, and it is deleted when you sign out.
* **Settings and logs:** in `~/.config/guidrive` and `~/.local/state/guidrive`.
  Logs contain file names and error messages, and never leave your computer.

## Removing access

* Click **Sign Out** in GuiDrive. This revokes the token with Google and deletes
  the local cache.
* You can also revoke access at any time at <https://myaccount.google.com/permissions>.

## Google API Services User Data Policy

GuiDrive's use of information received from Google APIs complies with the
[Google API Services User Data Policy](https://developers.google.com/terms/api-services-user-data-policy),
including the Limited Use requirements.

## Contact

Questions or concerns: open an issue at <https://github.com/IAmCainey/GuiDrive/issues>.
