import json
import os
import shutil
import subprocess
import wave
from functools import lru_cache
from http.client import HTTPConnection
from pathlib import Path


PORT = 17493


def request(route, payload=None, content_type='application/json'):
    # Direct loopback only. Never send book text through a proxy or redirect.
    conn = HTTPConnection('127.0.0.1', PORT, timeout=1800 if payload else 5)
    try:
        if payload is None:
            conn.request('GET', route)
        else:
            body = payload if isinstance(payload, bytes) else json.dumps(payload)
            conn.request('POST', route, body, {'Content-Type': content_type})
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError(f'Voicebox HTTP {response.status}: {response.read(512).decode(errors="replace")}')
        return response.read()
    except OSError as exc:
        raise RuntimeError(f'Check local Voicebox at 127.0.0.1:{PORT}. {exc}') from exc
    finally:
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
    result = subprocess.run(args, cwd=folder, capture_output=True, encoding='utf-8', errors='replace')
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
    if not isinstance(result, dict) or not isinstance(result.get('text'), str):
        raise ValueError('Invalid Whisper response')
    return result['text']


def adjust(raw, output, pitch, tempo, pause):
    filters = (f'aresample=24000,asetrate={round(24000*pitch)},aresample=24000,'
               f'atempo={tempo/pitch:.6f},apad=pad_len={pause*24}')
    run(output.parent, tool('ffmpeg'), '-nostdin', '-y', '-v', 'error', '-i', str(raw),
        '-af', filters, '-ac', '1', '-c:a', 'pcm_s16le', str(output))
    wav_info(output)


def master(folder, tracks):
    mastered = []
    for index, (title, paths) in enumerate(tracks):
        playlist = folder / 'takes.txt'
        playlist.write_text(''.join(f'file {p.name}\n' for p in paths))
        output = folder / f'chapter-{index}.wav'
        run(folder, tool('ffmpeg'), '-nostdin', '-y', '-v', 'error', '-f', 'concat', '-i', playlist.name,
            '-af', 'loudnorm=I=-19:TP=-2:LRA=9,aresample=24000,alimiter=limit=0.85:level=false:latency=true',
            '-ac', '1', '-c:a', 'pcm_s16le', output.name)
        mastered.append((title, [output]))
    return mastered


def assemble(folder, source, tracks, cover, name='audiobook.m4b'):
    files = []
    metadata = [';FFMETADATA1', f'title={escape(source.title)}', f'artist={escape(source.author)}',
                f'album={escape(source.title)}', 'genre=Audiobook']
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
        rate = layout[0]
        starts.append(start / rate)
        metadata.extend(['[CHAPTER]', f'TIMEBASE=1/{rate}', f'START={start}',
                         f'END={frames}', f'title={escape(title)}'])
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
    chapters = probe['chapters']
    if (not any(s['codec_name'] == 'aac' for s in probe['streams'])
            or abs(float(probe['format']['duration']) - frames / rate) > 0.25
            or len(chapters) != len(tracks)
            or any(abs(float(c['start_time']) - start) > 0.01 or c['tags']['title'] != title
                   for c, start, (title, _) in zip(chapters, starts, tracks))):
        raise ValueError('M4B audio or chapter verification failed.')
    return (folder / 'pending.m4b').replace(folder / name)
