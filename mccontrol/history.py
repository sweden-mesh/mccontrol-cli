"""The sealed history the command server keeps per node (W-65): the alive messages and announces it
saw, unread, with the time each arrived, fetched over MQTT.

The format is `planning/mccontrol/w65-history-breakdown-20261130.md` and mccontrol-spec's wire format
(section "History"); the vectors are `vectors/history-vectors.json`. In short:

    request  mcc/hist/<RID>  b64url( 'Q' ‖ start u32 ‖ count u8 (1..32) ‖ count x key (32) )
    answer   mcc/h/<RID>     b64url( 'H' ‖ chunk number u16 ‖ flags u8 ‖ key (32) ‖ n x record ), n <= 62
             flags: bit 0 the last chunk, bit 1 cut short by a cap (512 chunks an answer, or the
             login's 16 MiB of answers an hour); then ask again for what is missing
    record   arrival u32 (server clock) ‖ kind u8 ‖ 189 bytes
             'A' the alive message's 189 bytes; 'M' the signed announce's bytes 1..164, zeros to 189;
             'O' offline (the will: an empty alive), 189 zeros

Each chunk holds one key's records, oldest first; a key with no record has no chunk; an answer with no
record at all, or no budget left, is one empty chunk, flagged last, with a zero key. The server opens nothing: each record
opens with mcc3.open_alive / mcc3.open_signed_announce as the live message would.

Nothing here connects or sends.
"""

import struct

from . import mcc3

REQUEST_TOPIC_PREFIX = f"{mcc3.TOPIC_ROOT}hist/"
REPLY_TOPIC_PREFIX = f"{mcc3.TOPIC_ROOT}h/"

KIND_REQUEST = 0x51              # "Q"
KIND_CHUNK = 0x48                # "H"
KIND_ALIVE = mcc3.KIND_ALIVE     # "A" 0x41
KIND_ANNOUNCE = mcc3.KIND_ANNOUNCE   # "M" 0x4D
KIND_OFFLINE = 0x4F              # "O"
RECORD_KINDS = (KIND_ALIVE, KIND_ANNOUNCE, KIND_OFFLINE)

KEY_LEN = 32
BODY = mcc3.ALIVE_SIZE           # 189
ANNOUNCE_TRAVEL = mcc3.ANNOUNCE_SIGNED_SIZE - 1    # 164: the announce's bytes 1..164
RECORD = 4 + 1 + BODY            # 194
REQUEST_HEAD = 1 + 4 + 1         # 6
MAX_KEYS = 32
REQUEST_SIZES = tuple(REQUEST_HEAD + KEY_LEN * k for k in range(1, MAX_KEYS + 1))
CHUNK_HEAD = 1 + 2 + 1 + KEY_LEN     # 36
MAX_PACKET = 16384               # Mosquitto's max_packet_size on the command server
MAX_CHUNK_CHARS = MAX_PACKET - 256   # a chunk's text, with room for the topic and the MQTT header
CHUNK_RECORDS = (MAX_CHUNK_CHARS * 3 // 4 - CHUNK_HEAD) // RECORD   # 62
FLAG_LAST, FLAG_CUT = 0x01, 0x02
MAX_ANSWER_CHUNKS = 512          # about 8 MB of text: well inside Mosquitto's default queue of 1000

# What the server keeps (operator 2026-11-30): ages by the server's clock when it thins a key's file,
# which it does for each key at least once a day, so a record may outlive its tier by up to a day.
KEEP_ALL_SECS = 7 * 86400        # every record
HOURLY_UNTIL_SECS = 90 * 86400   # then the first of each kind in each hour
SIX_HOURLY_UNTIL_SECS = 400 * 86400  # then the first of each kind in each 6 h
ANNOUNCE_SECS = 400 * 86400      # every announce
DROP_AFTER_SECS = 400 * 86400    # nothing older; a key's file goes with its last record
HOUR, SIX_HOURS = 3600, 21600

# The server's caps.
REQUESTS_PER_HOUR = 60           # per login
BYTES_PER_HOUR = 16 * 1024 * 1024    # answer text per login
MAX_STORED_KEYS = 50000


class HistoryError(ValueError):
    """A request, chunk or record that is not of the format; its text is the vectors' outcome."""


def request_topic(rid):
    return REQUEST_TOPIC_PREFIX + mcc3.reply_topic(rid).rsplit("/", 1)[1]


def reply_topic(rid):
    return REPLY_TOPIC_PREFIX + mcc3.reply_topic(rid).rsplit("/", 1)[1]


def _key(k):
    raw = bytes.fromhex(k) if isinstance(k, str) else bytes(k)
    if len(raw) != KEY_LEN:
        raise HistoryError("a key is 32 bytes")
    return raw


def encode_request(start, keys):
    """The request's payload: records that arrived at or after `start` (Unix seconds), for 1..32 keys."""
    keys = [_key(k) for k in keys]
    if not 1 <= len(keys) <= MAX_KEYS:
        raise HistoryError(f"1 to {MAX_KEYS} keys")
    if not 0 <= start <= 0xFFFFFFFF:
        raise HistoryError("start is a u32")
    return mcc3.b64(struct.pack("<BIB", KIND_REQUEST, start, len(keys)) + b"".join(keys))


def decode_request(payload):
    """`(start, [KEY hex])`, or HistoryError."""
    try:
        raw = mcc3.unb64(payload)
    except Exception:
        raise HistoryError("not-base64url") from None
    if not raw or raw[0] != KIND_REQUEST:
        raise HistoryError("not-request")
    if len(raw) < REQUEST_HEAD:
        raise HistoryError("bad-size")
    start, count = struct.unpack_from("<IB", raw, 1)
    if not 1 <= count <= MAX_KEYS or len(raw) != REQUEST_HEAD + KEY_LEN * count:
        raise HistoryError("bad-size")
    keys = [raw[REQUEST_HEAD + KEY_LEN * i:REQUEST_HEAD + KEY_LEN * (i + 1)].hex().upper() for i in range(count)]
    return start, keys


def record(arrival, kind, body=b""):
    """One 194-byte record. `body`: the alive's 189 bytes, the announce's 165 (its first byte dropped)
    or 164, nothing for offline."""
    body = bytes(body)
    if kind == KIND_ALIVE and len(body) != BODY:
        raise HistoryError("an alive record holds 189 bytes")
    if kind == KIND_ANNOUNCE:
        if len(body) == mcc3.ANNOUNCE_SIGNED_SIZE:
            body = body[1:]
        if len(body) != ANNOUNCE_TRAVEL:
            raise HistoryError("an announce record holds bytes 1..164")
    if kind == KIND_OFFLINE and body:
        raise HistoryError("an offline record holds nothing")
    if kind not in RECORD_KINDS:
        raise HistoryError("unknown kind")
    return struct.pack("<IB", arrival, kind) + body + bytes(BODY - len(body))


def parse_record(raw):
    """`{arrival, kind, payload}`: `payload` is what the live message carried, ready for mcc3 to open
    (the alive's b64url text; the announce's 165 bytes with byte 0 made again from the key; None
    for offline)."""
    raw = bytes(raw)
    if len(raw) != RECORD:
        raise HistoryError("bad-size")
    arrival, kind = struct.unpack_from("<IB", raw, 0)
    body = raw[5:]
    if kind == KIND_ALIVE:
        payload = mcc3.b64(body)
    elif kind == KIND_ANNOUNCE:
        if any(body[ANNOUNCE_TRAVEL:]):
            raise HistoryError("bad-padding")
        payload = body[:1] + body[:ANNOUNCE_TRAVEL]
    elif kind == KIND_OFFLINE:
        if any(body):
            raise HistoryError("bad-padding")
        payload = None
    else:
        raise HistoryError("unknown-kind")
    return {"arrival": arrival, "kind": kind, "payload": payload}


def encode_chunk(number, flags, key, records):
    if not 0 <= len(records) <= CHUNK_RECORDS:
        raise HistoryError(f"at most {CHUNK_RECORDS} records a chunk")
    return mcc3.b64(struct.pack("<BHB", KIND_CHUNK, number, flags) + _key(key) + b"".join(records))


def decode_chunk(payload):
    """`{number, last, cut, key, records: [194-byte records]}`, or HistoryError."""
    try:
        raw = mcc3.unb64(payload)
    except Exception:
        raise HistoryError("not-base64url") from None
    if len(raw) < CHUNK_HEAD or raw[0] != KIND_CHUNK or (len(raw) - CHUNK_HEAD) % RECORD:
        raise HistoryError("not-chunk")
    n = (len(raw) - CHUNK_HEAD) // RECORD
    if n > CHUNK_RECORDS:
        raise HistoryError("not-chunk")
    number, flags = struct.unpack_from("<HB", raw, 1)
    return {"number": number, "last": bool(flags & FLAG_LAST), "cut": bool(flags & FLAG_CUT),
            "key": raw[4:CHUNK_HEAD].hex().upper(),
            "records": [raw[CHUNK_HEAD + RECORD * i:CHUNK_HEAD + RECORD * (i + 1)] for i in range(n)]}


def answer(start, keys, stored, max_chunks=MAX_ANSWER_CHUNKS, budget=None):
    """The chunks the server sends for a request (the reference for the broker's tests): `stored` maps
    KEY hex to its records in file order; only those with arrival >= start, per key in request order.
    A chunk is sent only while the text sent stays within `budget` characters and there are at most
    `max_chunks`; the last one sent is then flagged cut. Nothing fits: one empty chunk, flagged cut."""
    parts = []
    for k in keys:
        recs = [r for r in stored.get(k.upper(), []) if struct.unpack_from("<I", r, 0)[0] >= start]
        parts += [(k, recs[i:i + CHUNK_RECORDS]) for i in range(0, len(recs), CHUNK_RECORDS)]
    out, spent, cut = [], 0, False
    for k, recs in parts:
        size = len(encode_chunk(0, 0, k, recs))
        if len(out) == max_chunks or (budget is not None and spent + size > budget):
            cut = True
            break
        out.append((k, recs))
        spent += size
    if not out:
        out = [(bytes(KEY_LEN), [])]
    flags = FLAG_LAST | (FLAG_CUT if cut else 0)
    return [encode_chunk(i, flags if i == len(out) - 1 else 0, k, recs) for i, (k, recs) in enumerate(out)]


def thin(records, now):
    """What the hourly sweep keeps of one key's records, in file order: the tiers above. Within a tier the
    first of each kind in each hour (or 6 h, by arrival // size) is kept: a record is kept when the last
    record of its kind kept before it, in file order, fell in another bucket of that size."""
    kept, last = [], {}
    for r in records:
        arrival, kind = struct.unpack_from("<IB", r, 0)
        age = now - arrival
        prev = last.get(kind)
        if age >= DROP_AFTER_SECS:
            continue
        if age >= KEEP_ALL_SECS and kind != KIND_ANNOUNCE:
            size = HOUR if age < HOURLY_UNTIL_SECS else SIX_HOURS
            if prev is not None and prev // size == arrival // size:
                continue
        kept.append(r)
        last[kind] = arrival
    return kept
