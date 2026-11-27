import io
import wave
import struct

from wad_reference import get_sounds, get_music



def test_sound_count(con, wad_lumps):
    expected = len(get_sounds(wad_lumps))

    actual = con.execute(
        "SELECT COUNT(*) FROM sound_assets"
    ).fetchone()[0]

    assert actual == expected




def test_sound_data(con, wad_lumps):
    expected = get_sounds(wad_lumps)

    rows = con.execute(
        """
        SELECT name, wav_data
        FROM sound_assets
        """
    ).fetchall()

    actual = {}

    for name, wav_data in rows:
        with wave.open(io.BytesIO(wav_data), "rb") as wav_file:

            assert wav_file.getnchannels() == 1
            assert wav_file.getsampwidth() == 1
            assert wav_file.getcomptype() == "NONE"

            sample_rate = wav_file.getframerate()
            sample_count = wav_file.getnframes()

            samples = wav_file.readframes(sample_count)

            actual[name] = (
                sample_rate,
                sample_count,
                samples,
            )

    assert actual == expected


def test_music_count(con, wad_lumps):
    expected = len(get_music(wad_lumps))

    actual = con.execute(
        "SELECT COUNT(*) FROM music_assets"
    ).fetchone()[0]

    assert actual == expected




def test_music_mus_data(con, wad_lumps):
    expected = get_music(wad_lumps)

    rows = con.execute(
        """
        SELECT name, mus_data
        FROM music_assets
        """
    ).fetchall()

    actual = dict(rows)

    assert actual == expected



def test_music_midi_structure(con):
    rows = con.execute(
        """
        SELECT name, midi_data
        FROM music_assets
        """
    ).fetchall()

    assert rows

    for name, midi in rows:
        assert len(midi) >= 22
        assert midi[:4] == b"MThd"

        header_length, midi_format, tracks, division = \
            struct.unpack_from(">IHHH", midi, 4)

        assert header_length == 6
        assert midi_format == 0
        assert tracks == 1
        assert division == 70

        assert midi[14:18] == b"MTrk"

        track_length = struct.unpack_from(
            ">I", midi, 18
        )[0]

        assert len(midi) == 22 + track_length

        assert midi.endswith(b"\xff\x2f\x00")



def test_music_audio_fields(con):
    actual = con.execute(
        """
        SELECT COUNT(*)
        FROM music_assets
        WHERE audio_data IS NOT NULL
           OR audio_format IS NOT NULL
        """
    ).fetchone()[0]

    assert actual == 0 



def test_map_music(con):
    actual = con.execute(
        """
        SELECT m.name, mm.music_name
        FROM maps m
        JOIN map_music mm
            ON mm.map_id = m.map_id
        JOIN music_assets ma
            ON ma.name = mm.music_name
        """
    ).fetchall()

    assert actual == [("E1M1", "D_E1M1")]
