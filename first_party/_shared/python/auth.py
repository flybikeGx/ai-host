"""Local administrator credential shared by first-party management APIs.

When ``AGENT_BASE_WEB_TOKEN`` is not set, each package's store gets one stable
per-directory ``admin-token`` file. Both the knowledge console and the file hub
console use this same helper instead of keeping their own copies of the logic.
"""
import os
import secrets


def admin_secret(store):
    if os.environ.get('AGENT_BASE_WEB_TOKEN'):
        return os.environ['AGENT_BASE_WEB_TOKEN']
    file = store.root / 'admin-token'
    try:
        fd = os.open(file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w') as stream:
            stream.write(secrets.token_urlsafe(32))
    except FileExistsError:
        pass
    return file.read_text().strip()
