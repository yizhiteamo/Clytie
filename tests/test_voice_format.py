"""Synthetic container headers and packets, never recordings or model calls."""

from struct import pack

import pytest

from clytie.agent.audio_format import describe_audio


def chunk(tag, body):
    return tag + pack("<I", len(body)) + body + bytes(len(body) % 2)


def wave_file(codec=1):
    fmt = pack("<HHIIHH", codec, 1, 8000, 16_000, 2, 16)
    body = b"WAVE" + chunk(b"JUNK", b"x") + chunk(b"fmt ", fmt) + chunk(b"data", bytes(8000))
    return b"RIFF" + pack("<I", len(body)) + body


def mp3_frame(header=b"\xff\xfb\x90\x00", offset=36, metadata=b""):
    frame = bytearray(417)
    frame[:4] = header
    frame[offset : offset + len(metadata)] = metadata
    return bytes(frame)


def ogg_page(serial, sequence, flags, granule, packets):
    # These one-byte laces describe complete packets shorter than 255 bytes.
    header = b"OggS" + pack("<BBqIIIB", 0, flags, granule, serial, sequence, 0, len(packets))
    return header + bytes(map(len, packets)) + b"".join(packets)


def test_wave_pcm_uses_frame_width_and_other_codecs_defer_to_decoder():
    assert describe_audio(wave_file()) == ("audio/wav", 0.5)
    assert describe_audio(wave_file(17)) == ("audio/wav", None)


@pytest.mark.parametrize(
    ("tag", "header", "rate", "samples", "offset"),
    [
        (b"Xing", b"\xff\xfb\x90\x00", 44_100, 1152, 36),
        (b"Info", b"\xff\xf3\x80\xc0", 22_050, 576, 13),
        (b"Xing", b"\xff\xe2\x80\x00", 11_025, 576, 23),
    ],
)
def test_mp3_xing_and_info_duration_uses_mpeg_version_and_channel_mode(
    tag, header, rate, samples, offset
):
    frame = mp3_frame(header, offset, tag + pack(">II", 1, 2500))
    metadata = b"ID3" + bytes([4, 0, 0, 0, 0, 0, 3]) + b"tag"
    assert describe_audio(metadata + frame) == ("audio/mpeg", 2500 * samples / rate)


def test_mp3_vbri_frame_count_and_missing_metadata():
    vbri = b"VBRI" + pack(">HHHII", 1, 0, 0, 100_000, 500)
    assert describe_audio(mp3_frame(metadata=vbri)) == ("audio/mpeg", 500 * 1152 / 44_100)
    assert describe_audio(mp3_frame()) == ("audio/mpeg", None)


def test_gapless_xing_excludes_encoder_delay_and_padding():
    encoder = b"LAME" + bytes(17) + ((100 << 12) + 28).to_bytes(3, "big")
    xing = b"Xing" + pack(">II", 1, 100) + encoder
    assert describe_audio(mp3_frame(metadata=xing)) == ("audio/mpeg", (115_200 - 128) / 44_100)


@pytest.mark.parametrize("timeline_offset", [0, 100 * 48_000])
def test_ogg_opus_uses_48khz_pre_skip_and_cropped_start(timeline_offset):
    pre_skip = 312
    header = b"OpusHead" + pack("<BBHIhB", 1, 1, pre_skip, 16_000, 0, 0)
    data = b"".join(
        [
            ogg_page(10, 0, 2, 0, [header]),
            ogg_page(10, 1, 0, 0, [b"OpusTags" + bytes(8)]),
            ogg_page(10, 2, 0, timeline_offset + 960, [b"\x98\x00"]),
            ogg_page(10, 3, 4, timeline_offset + 48_000 + pre_skip, [b"\x98\x00"] * 50),
        ]
    )
    assert describe_audio(data) == ("audio/ogg", 1)


def test_ogg_vorbis_sample_rate_and_uncertain_duration():
    header = b"\x01vorbis" + pack("<IBIiiiBB", 0, 1, 44_100, 0, 0, 0, 0xA8, 1)
    first = ogg_page(20, 0, 2, 0, [header])
    assert describe_audio(first + ogg_page(20, 1, 4, 88_200, [b"packet"])) == ("audio/ogg", 2)
    assert describe_audio(first + ogg_page(21, 1, 4, 88_200, [b"packet"])) == ("audio/ogg", None)
    assert describe_audio(first) == ("audio/ogg", None)


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"fictional",
        b"ID3",
        b"ID3\x04\x00\x00\x00\x00\x00\x00",
        b"ID3\x04\x00\x00\x00\x80\x00\x00" + mp3_frame(),
        b"\xff\xfb\x90",
        mp3_frame(b"\xff\xeb\x90\x00"),
        mp3_frame(b"\xff\xfb\xfc\x00"),
        b"OggS",
        b"OggS\x01" + bytes(45),
        wave_file()[:-2],
        b"RIFF" + pack("<I", 12) + b"WAVEdata" + bytes(4),
    ],
)
def test_invalid_or_truncated_headers_are_rejected(data):
    with pytest.raises(ValueError):
        describe_audio(data)
