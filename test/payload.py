"""The file the smoke test sends over DCC — deterministic, so the sender
(fakeirc.py) and the checker (drive.py) agree on its bytes without sharing a
volume. The name carries the real CRC32 the way release files do, which makes
Lurker verify it (`crc_status: ok`)."""
import hashlib
import zlib

SIZE = 3 * 1024 * 1024 + 123


def content():
    return bytes((i * 31 + 7) % 251 for i in range(SIZE))


def crc32_hex(data):
    return f"{zlib.crc32(data) & 0xFFFFFFFF:08X}"


def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


def filename(data):
    return f"cn-irc-smoke_[{crc32_hex(data)}].bin"
