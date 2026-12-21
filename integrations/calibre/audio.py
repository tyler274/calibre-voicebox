import json
import os
import shutil
import subprocess
import wave
from contextlib import suppress
from functools import lru_cache
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from socket import SHUT_RDWR
from threading import Timer


PORT = 17493


class ServiceUnavailable(ConnectionError):
    """Retry at queue level, not three times in succession for the same take."""


def request(route, payload=None, content_type='application/json'):
    # Direct loopback only. Never send book text through a proxy or redirect.
    conn = HTTPConnection('127.0.0.1', PORT, timeout=5)
    deadline = None
    try:
        conn.connect()
        sock = conn.sock
        seconds = 300 if payload is not None else 5
        sock.settimeout(seconds)

        # Socket timeouts alone never fire if a stalled service trickles bytes.
        def expire():
            with suppress(OSError):
                sock.shutdown(SHUT_RDWR)

        deadline = Timer(seconds, expire)
        deadline.daemon = True
        deadline.start()
        if payload is None:
            conn.request('GET', route)
        else:
            body = payload if isinstance(payload, bytes) else json.dumps(payload)
            conn.request('POST', route, body, {'Content-Type': content_type})
        response = conn.getresponse()
        if response.status != 200:
            error = ServiceUnavailable if response.status in (408, 429) or response.status >= 500 else ValueError
            raise error(f'Voicebox HTTP {response.status}: {response.read(512).decode(errors="replace")}')
        return response.read()
    except ServiceUnavailable:
        raise
    except (OSError, HTTPException) as exc:
        raise ServiceUnavailable(f'Check local Voicebox at 127.0.0.1:{PORT}. {exc}') from exc
    finally:
        if deadline:
            deadline.cancel()
        conn.close()


def profiles():
    return json.loads(request('/profiles'))


def speech(narrator, text, path):
    current = next((p for p in profiles() if p['id'] == narrator.profile), None)
    if not current or current['updated_at'] != narrator.revision:
        raise ValueError('The narrator changed. Reopen the book and preview the updated voice.')
    data = request('/v1/audio/speech', {'model': narrator.engine, 'voice': narrator.profile,
                                       'input': text, 'response_format': 'wav'})
    pending = path.with_suffix('.tmp')
    pending.write_bytes(data)
    wav_info(pending)
    pending.replace(path)


def wav_info(path):
    with wave.open(str(path), 'rb') as wav:
        frames = wav.getnframes()
        if not frames or not wav.getframerate():
            raise ValueError('Voicebox returned empty audio.')
        wav.setpos(frames - 1)
        if len(wav.readframes(1)) != wav.getnchannels() * wav.getsampwidth():
            raise ValueError('Voicebox returned incomplete audio.')
        return frames, (wav.getframerate(), wav.getnchannels(), wav.getsampwidth())


def check_signal(path):
    _, (_, _, width) = wav_info(path)
    silence = b'\x80' if width == 1 else b'\x00'
    with wave.open(str(path), 'rb') as wav:
        while chunk := wav.readframes(24000):
            if chunk.count(silence) != len(chunk):
                return
    raise ValueError('Silent audio.')


@lru_cache(maxsize=2)
def tool(name):
    binary = shutil.which(name)
    if not binary and Path('/nix/store').is_dir():
        binary = next((str(p) for p in sorted(Path('/nix/store').glob(f'*-ffmpeg-*/bin/{name}'))
                       if os.access(p, os.X_OK)), None)
    if not binary:
        raise FileNotFoundError(f'Install {name} and make it available on Calibre’s PATH.')
    return binary


def check_tools():
    tool('ffmpeg')
    tool('ffprobe')


def run(folder, *args):
    timeout = 1800 if 'concat' in args else 120
    try:
        result = subprocess.run(args, cwd=folder, capture_output=True, encoding='utf-8', errors='replace',
                                timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f'{Path(args[0]).name} timed out after {timeout} seconds.') from exc
    if result.returncode:
        raise RuntimeError(result.stderr[-1500:] or f'{args[0]} failed')
    return result.stdout


def escape(value):
    value = ' '.join(value.splitlines())
    for char in '\\=;#':
        value = value.replace(char, '\\' + char)
    return value


def transcribe(path):
    boundary = os.urandom(16).hex()
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="model"\r\n\r\nwhisper-base\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="take.wav"\r\n'
            'Content-Type: audio/wav\r\n\r\n').encode() + path.read_bytes() + f'\r\n--{boundary}--\r\n'.encode()
    result = json.loads(request('/v1/audio/transcriptions', body, f'multipart/form-data; boundary={boundary}'))
    text = result.get('text') if isinstance(result, dict) else None
    if not isinstance(text, str) or not text.strip():
        raise ValueError('Missing Whisper transcript')
    return text.strip()


def adjust(raw, output, pitch, tempo, pause):
    filters = (f'aresample=24000,asetrate={round(24000*pitch)},aresample=24000,'
               f'atempo={tempo/pitch:.6f},apad=pad_len={pause*24}')
    run(output.parent, tool('ffmpeg'), '-nostdin', '-y', '-v', 'error', '-i', str(raw),
        '-af', filters, '-ac', '1', '-c:a', 'pcm_s16le', str(output))
    wav_info(output)


def master(folder, tracks):
    mastered = []
    for index, (title, paths) in enumerate(tracks):
        expected = sum(wav_info(path)[0] for path in paths)
        playlist = folder / 'takes.txt'
        playlist.write_text(''.join(f'file {p.name}\n' for p in paths))
        output = folder / f'chapter-{index}.wav'
        run(folder, tool('ffmpeg'), '-nostdin', '-y', '-v', 'error', '-f', 'concat', '-i', playlist.name,
            '-af', 'loudnorm=I=-19:TP=-2:LRA=9,aresample=24000,alimiter=limit=0.85:level=false:latency=true',
            '-ac', '1', '-c:a', 'pcm_s16le', output.name)
        frames, layout = wav_info(output)
        if layout != (24000, 1, 2) or abs(frames - expected) > 24:
            raise ValueError(f'Mastering changed the duration of {title}.')
        mastered.append((title, [output]))
    return mastered


def assemble(folder, source, tracks, cover, name='audiobook.m4b', *, unchecked=False):
    return assemble_indexed(folder, source, tracks, cover, name, unchecked=unchecked)[0]


def assemble_indexed(folder, source, tracks, cover, name, markers=None, *, unchecked=False):
    """Encode once; optional (PCM frame, title) markers replace track chapters.

    Return the file and measured (start seconds, end seconds, title) chapters.
    """
    files = []
    metadata = [';FFMETADATA1', f'title={escape(source.title)}', f'artist={escape(source.author)}',
                f'album={escape(source.title)}', 'genre=Audiobook']
    if unchecked:
        metadata.append('comment=Unchecked narration. Audio has not passed transcript verification.')
    frames = 0
    layout = None
    starts = []
    for title, paths in tracks:
        start = frames
        for path in paths:
            count, params = wav_info(path)
            if layout and params != layout:
                raise ValueError('Voicebox changed WAV format during rendering.')
            layout = params
            frames += count
            files.append(f'file {path.name}')
        starts.append((start, title))
    if not layout:
        raise ValueError('No audio to assemble.')
    rate = layout[0]
    if markers is not None:
        starts = list(markers)
    if not starts or starts[0][0] != 0:
        raise ValueError('Missing first chapter.')
    for index, (start, title) in enumerate(starts):
        end = starts[index + 1][0] if index + 1 < len(starts) else frames
        if end <= start:
            raise ValueError('Chapter markers must increase within the audio.')
        metadata.extend(['[CHAPTER]', f'TIMEBASE=1/{rate}', f'START={start}',
                         f'END={end}', f'title={escape(title)}'])
    (folder / 'parts.txt').write_text('\n'.join(files) + '\n', encoding='utf-8')
    (folder / 'tags.txt').write_text('\n'.join(metadata) + '\n', encoding='utf-8')
    args = [tool('ffmpeg'), '-nostdin', '-y', '-v', 'error', '-f', 'concat', '-i', 'parts.txt',
            '-f', 'ffmetadata', '-i', 'tags.txt']
    if cover:
        (folder / 'cover.jpg').write_bytes(cover)
        args.extend(['-i', 'cover.jpg', '-map', '2:v', '-c:v', 'mjpeg', '-disposition:v', 'attached_pic'])
    run(folder, *args, '-map', '0:a', '-map_metadata', '1', '-map_chapters', '1',
        '-c:a', 'aac', '-b:a', '96k', '-f', 'ipod', 'pending.m4b')
    probe = json.loads(run(folder, tool('ffprobe'), '-v', 'error', '-show_format', '-show_streams',
                           '-show_chapters', '-of', 'json', 'pending.m4b'))
    chapters = tuple((float(c['start_time']), float(c['end_time']), c['tags']['title'])
                     for c in probe['chapters'])
    if (not any(s['codec_name'] == 'aac' and abs(float(s['duration']) - frames / rate) <= 0.25
                for s in probe['streams'])
            or abs(float(probe['format']['duration']) - frames / rate) > 0.25
            or len(chapters) != len(starts)
            or any(abs(actual - start / rate) > 0.01 or end <= actual or label != title
                   for (actual, end, label), (start, title) in zip(chapters, starts))):
        raise ValueError('M4B audio or chapter verification failed.')
    return (folder / 'pending.m4b').replace(folder / name), chapters
