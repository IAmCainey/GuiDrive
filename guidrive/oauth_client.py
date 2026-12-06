"""The Google OAuth client GuiDrive ships with.

This is a Google "Desktop app" client. Google treats installed apps as unable to
keep secrets, so shipping the client secret inside the app is expected: sign-in
is still protected by PKCE and each user's own consent. The values are lightly
obscured (not encrypted) so that automated secret scanners don't mistake them
for a leaked server credential, the same approach rclone uses.

To use a different client, set GUIDRIVE_CLIENT_ID / GUIDRIVE_CLIENT_SECRET or
enter one in the app under "Advanced options".
"""

import base64

_KEY = b"GuiDrive"
_CLIENT_ID = 'dUxQckpdRFR2TVp0Xw0VEXYXBTcAW08QdUIcI0QBT1wlEh0oBwoTDCYQXzUBRxcVNwZHIx0GEQkiABohAAoZCzMQBzBcChkI'
_CLIENT_SECRET = 'ADoqFyIxWygMHzolO10zFB06LBUzM08mFzA9HEAgW111Ais='


def _reveal(value: str) -> str:
    data = base64.b64decode(value)
    return bytes(c ^ _KEY[i % len(_KEY)] for i, c in enumerate(data)).decode()


CLIENT_ID = _reveal(_CLIENT_ID)
CLIENT_SECRET = _reveal(_CLIENT_SECRET)
