"""Read container headers in memory. Leave uncertain durations to the decoder."""

from struct import unpack_from


def _wav(data):
    if data[8:12] != b"WAVE":
        raise ValueError("unsupported_audio")
    declared = int.from_bytes(data[4:8], "little")
    end = len(data) if declared == 0xFFFFFFFF else declared + 8
    if end > len(data):
        raise ValueError("invalid_wav")
    pos, bytes_per_second, has_format = 12, None, False
    # Unknown chunks may precede fmt or data. Bound the work on the intake loop.
    for _ in range(128):
        if pos + 8 > end:
            raise ValueError("invalid_wav")
        kind, size = unpack_from("<4sI", data, pos)
        pos += 8
        if kind == b"data" and not has_format:
            raise ValueError("invalid_wav")
        if kind == b"data" and size == 0xFFFFFFFF:
            return None
        if pos + size > end:
            raise ValueError("invalid_wav")
        if kind == b"fmt ":
            if size < 16:
                raise ValueError("invalid_wav")
            codec, channels, rate, _, align, bits = unpack_from("<HHIIHH", data, pos)
            if not channels or not rate:
                raise ValueError("invalid_wav")
            has_format = True
            if codec in (1, 3):  # PCM and IEEE float have fixed-size frames.
                if not bits or align != channels * ((bits + 7) // 8):
                    raise ValueError("invalid_wav")
                bytes_per_second = rate * align
        elif kind == b"data":
            return size / bytes_per_second if bytes_per_second else None
        pos += size + size % 2
    return None


def _mp3(data):
    pos = 0
    if data.startswith(b"ID3"):
        if (
            len(data) < 10
            or data[3] not in (2, 3, 4)
            or data[4] == 255
            or any(b & 128 for b in data[6:10])
        ):
            raise ValueError("invalid_id3")
        for octet in data[6:10]:
            pos = pos * 128 + octet
        pos += 10
        if data[3] == 4 and data[5] & 16:  # Optional ten-byte ID3v2.4 footer.
            pos += 10
    header = data[pos : pos + 4]
    if len(header) != 4 or header[0] != 255 or header[1] & 0xE6 != 0xE2:
        raise ValueError("unsupported_audio")
    version, frequency, bitrate = (header[1] >> 3) & 3, (header[2] >> 2) & 3, header[2] >> 4
    if version == 1 or frequency == 3 or bitrate == 15 or header[3] & 3 == 2:
        raise ValueError("invalid_mp3")
    rate = (44_100, 48_000, 32_000)[frequency] // {0: 4, 2: 2, 3: 1}[version]
    samples = 1152 if version == 3 else 576
    mono = header[3] >> 6 == 3
    side_bytes = (17 if mono else 32) if version == 3 else (9 if mono else 17)
    if len(data) < pos + 4 + side_bytes:
        raise ValueError("invalid_mp3")
    # Xing/Info follows side information; VBRI is 32 bytes past the MPEG header.
    xing = pos + 4 + side_bytes
    if not header[1] & 1 and data[xing : xing + 4] not in (b"Xing", b"Info"):
        xing += 2
    if data[xing : xing + 4] in (b"Xing", b"Info") and xing + 12 <= len(data):
        flags, frames = unpack_from(">II", data, xing + 4)
        if flags & 1 and frames:
            sample_count = frames * samples
            # For gapless files exclude the encoder's leading delay and trailing padding.
            encoder = xing + 12 + 4 * bool(flags & 2) + 100 * bool(flags & 4) + 4 * bool(flags & 8)
            if data[encoder : encoder + 4] in (b"LAME", b"Lavc", b"Lavf") and encoder + 24 <= len(
                data
            ):
                trim = int.from_bytes(data[encoder + 21 : encoder + 24], "big")
                sample_count -= (trim >> 12) + (trim & 0xFFF)
            return sample_count / rate if sample_count > 0 else None
    vbri = pos + 36
    if data[vbri : vbri + 6] == b"VBRI\x00\x01" and vbri + 18 <= len(data):
        frames = unpack_from(">I", data, vbri + 14)[0]
        return frames * samples / rate if frames else None
    return None


def _ogg_page(data, pos):
    if data[pos : pos + 5] != b"OggS\x00" or pos + 27 > len(data):
        raise ValueError("invalid_ogg")
    segments = data[pos + 26]
    start = pos + 27 + segments
    laces = data[pos + 27 : start]
    end = start + sum(laces)
    if end > len(data) or data[pos + 5] & ~7:
        raise ValueError("invalid_ogg")
    return start, end, laces


def _opus_initial_granule(data, tag_page, serial):
    """Count the first data page's samples to account for a cropped Opus timeline."""
    start, audio_page, laces = _ogg_page(data, tag_page)
    if (
        data[start : start + 8] != b"OpusTags"
        or not laces
        or laces[-1] == 255
        or data[tag_page + 14 : tag_page + 18] != serial
    ):
        return None
    start, _, laces = _ogg_page(data, audio_page)
    if data[audio_page + 5] & 3 or data[audio_page + 14 : audio_page + 18] != serial:
        return None
    packet, cursor, samples = start, start, 0
    for length in laces:
        cursor += length
        if length == 255:
            continue
        if cursor == packet:
            return None
        toc = data[packet]
        mode = toc >> 3
        if mode >= 16:
            duration = 120 << (mode % 4)
        elif mode >= 12:
            duration = 480 << (mode % 2)
        else:
            duration = (480, 960, 1920, 2880)[mode % 4]
        count = (1, 2, 2, 0)[toc & 3]
        if not count and cursor > packet + 1:
            count = data[packet + 1] & 63
        if not 0 < count * duration <= 5760:
            return None
        samples += count * duration
        packet = cursor
    granule = unpack_from("<q", data, audio_page + 6)[0]
    if not samples or granule < 0 or (granule < samples and not data[audio_page + 5] & 4):
        return None
    return max(0, granule - samples)


def _ogg(data):
    start, end, _ = _ogg_page(data, 0)
    if data[5] != 2 or start == end:
        raise ValueError("invalid_ogg")
    serial = data[14:18]
    opus = data.startswith(b"OpusHead", start, end)
    if opus:
        if end - start < 19 or data[start + 8] > 15 or not data[start + 9]:
            raise ValueError("invalid_opus")
        rate = 48_000
    elif data.startswith(b"\x01vorbis", start, end):
        if end - start < 30 or data[start + 7 : start + 11] != bytes(4) or not data[start + 11]:
            raise ValueError("invalid_vorbis")
        rate = unpack_from("<I", data, start + 12)[0]
        if not rate or not data[start + 29] & 1:
            raise ValueError("invalid_vorbis")
    else:
        return None
    # The last page is at most 255 lacing bytes and 255 * 255 payload bytes.
    last = data.rfind(b"OggS\x00", max(end, len(data) - 65_307))
    if (
        last < 0
        or last + 27 > len(data)
        or not data[last + 5] & 4
        or data[last + 14 : last + 18] != serial
    ):
        return None
    if _ogg_page(data, last)[1] != len(data):
        return None
    granule = unpack_from("<q", data, last + 6)[0]
    start_sample = 0
    if opus:
        pre_skip = unpack_from("<H", data, start + 10)[0]
        offset = _opus_initial_granule(data, end, serial)
        if offset is None:
            return None
        start_sample = offset + pre_skip
    return (granule - start_sample) / rate if granule >= start_sample else None


def describe_audio(data):
    """Return the detected media type and duration in seconds when headers provide one."""
    if data.startswith(b"RIFF"):
        return "audio/wav", _wav(data)
    if data.startswith(b"OggS"):
        return "audio/ogg", _ogg(data)
    return "audio/mpeg", _mp3(data)
