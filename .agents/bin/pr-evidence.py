#!/usr/bin/env python3
"""Validate PR evidence metadata and bytes, not approval or visual correctness."""
import argparse
import datetime
import hashlib
import json
from pathlib import Path
import sys
import struct
import subprocess
import zlib
from urllib.parse import urlparse


def subject_digest(root):
    # Git diff bytes are hashed, never emitted or stored. Untracked paths/metadata
    # are included without reading their potentially sensitive contents.
    root = Path(root)
    h = hashlib.sha256()
    for domain, args in ((b'index\0', ['diff', '--cached', '--binary', 'HEAD']), (b'worktree\0', ['diff', '--binary'])):
        payload = subprocess.check_output(['git', '-C', str(root), *args])
        h.update(domain + str(len(payload)).encode() + b'\0' + payload)
    names = subprocess.check_output(['git', '-C', str(root), 'ls-files', '--others', '--exclude-standard', '-z']).split(b'\0')
    for name in sorted(filter(None, names)):
        if name.startswith(b'build/reports/'):
            continue
        path = root / name.decode()
        st = path.lstat()
        h.update(name + b'\0' + str((st.st_mode, st.st_size, st.st_mtime_ns)).encode())
    return h.hexdigest()


def decode_media(path, raw):
    if raw.startswith(b'\x89PNG\r\n\x1a\n'):
        pos = 8; header = None; compressed = bytearray(); ended = False
        while pos < len(raw):
            if pos + 12 > len(raw): raise ValueError('truncated PNG chunk')
            length = struct.unpack('>I', raw[pos:pos+4])[0]
            kind = raw[pos+4:pos+8]; data = raw[pos+8:pos+8+length]
            if pos+12+length > len(raw): raise ValueError('truncated PNG chunk')
            crc = struct.unpack('>I', raw[pos+8+length:pos+12+length])[0]
            if zlib.crc32(kind+data) & 0xffffffff != crc: raise ValueError('PNG CRC mismatch')
            if header is None and kind != b'IHDR': raise ValueError('PNG IHDR must be first')
            if kind == b'IHDR':
                if header is not None or length != 13: raise ValueError('invalid PNG header')
                header = struct.unpack('>IIBBBBB', data)
            elif kind == b'IDAT': compressed.extend(data)
            elif kind == b'IEND':
                if length or pos+12 != len(raw): raise ValueError('invalid PNG end')
                ended = True; break
            elif kind[0] & 32 == 0 and kind != b'PLTE': raise ValueError('unknown critical PNG chunk')
            pos += 12+length
        if not ended or not header or not compressed: raise ValueError('incomplete PNG')
        width, height, depth, color, compression, filtering, interlace = header
        channels = {0:1, 2:3, 4:2, 6:4}.get(color)
        if not channels or depth != 8 or compression or filtering or interlace:
            raise ValueError('use non-interlaced 8-bit grayscale/RGB/RGBA PNG')
        if not 0 < width <= 16384 or not 0 < height <= 16384: raise ValueError('invalid PNG dimensions')
        stride = width*channels; expected = height*(stride+1)
        if expected > 128*1024*1024: raise ValueError('PNG too large')
        decoder = zlib.decompressobj(); pixels = decoder.decompress(compressed, expected+1)
        if len(pixels) != expected or not decoder.eof or decoder.unused_data: raise ValueError('invalid PNG pixel data')
        previous = bytearray(stride)
        for row in range(height):
            offset = row*(stride+1); mode = pixels[offset]
            if mode > 4: raise ValueError('invalid PNG filter')
            current = bytearray(pixels[offset+1:offset+1+stride])
            for i in range(stride):
                a = current[i-channels] if i >= channels else 0; b = previous[i]; c = previous[i-channels] if i >= channels else 0
                if mode == 1: predictor = a
                elif mode == 2: predictor = b
                elif mode == 3: predictor = (a+b)//2
                elif mode == 4:
                    q=a+b-c; distances=(abs(q-a),abs(q-b),abs(q-c)); predictor=(a,b,c)[distances.index(min(distances))]
                else: predictor = 0
                current[i] = (current[i]+predictor)&255
            previous=current
        return
    # Reject non-media containers before invoking a decoder. Never allow a
    # playlist/demuxer to fetch a network URL or another input protocol.
    if not (raw.startswith(b'\xff\xd8\xff') or (len(raw)>12 and raw[4:8]==b'ftyp') or raw.startswith(b'\x1aE\xdf\xa3')):
        raise ValueError('unsupported media signature')
    restrictions = ['-protocol_whitelist', 'file,pipe', '-format_whitelist', 'mov,matroska,webm,jpeg_pipe']
    # JPEG and recordings require a local media decoder; fail closed if missing.
    try:
        result = subprocess.run(['ffprobe','-v','error',*restrictions,'-show_streams','-of','json',str(path)], capture_output=True, text=True, timeout=30, check=True)
        streams = json.loads(result.stdout)['streams']
        if not any(x.get('codec_type') == 'video' and x.get('width',0)>0 and x.get('height',0)>0 for x in streams): raise ValueError('no decodable video/image stream')
        subprocess.run(['ffmpeg','-nostdin','-v','error',*restrictions,'-i',str(path),'-frames:v','1','-f','null','-'], capture_output=True, timeout=30, check=True)
    except (OSError, subprocess.SubprocessError, KeyError) as exc:
        raise ValueError('media decoding failed; install ffmpeg or provide supported PNG') from exc


def validate(manifest, issue, head, root=None):
    data = json.loads(Path(manifest).read_text())
    if data.get('issue') != issue or data.get('head') != head:
        raise ValueError('evidence issue/HEAD does not match current work')
    if root is not None and data.get('subject_sha256') != subject_digest(root):
        raise ValueError('evidence does not match current tracked diff/untracked metadata')
    if data.get('mode') == 'unavailable':
        for key in ('environment', 'limitations', 'unavailable_reason'):
            if not isinstance(data.get(key), str) or not data[key].strip():
                raise ValueError('unavailable evidence requires ' + key)
        checks = data.get('alternative_validation')
        if not isinstance(checks, list) or not checks:
            raise ValueError('alternative validation records required')
        for check in checks:
            if not check.get('command') or check.get('result') not in ('PASS', 'FAIL', 'NOT_RUN'):
                raise ValueError('alternative validation command/result required')
            path = Path(check.get('log_path', ''))
            if not path.is_absolute() or not path.is_file() or path.is_symlink():
                raise ValueError('alternative validation log required')
            if hashlib.sha256(path.read_bytes()).hexdigest() != check.get('sha256'):
                raise ValueError('alternative validation log hash mismatch')
        return data
    if data.get('mode') not in ('ui', 'backend-only'):
        raise ValueError('mode must be ui or backend-only')
    for key in ('environment', 'captured_at', 'scenario', 'limitations'):
        if not isinstance(data.get(key), str) or not data[key].strip():
            raise ValueError('required description: ' + key)
    timestamp = datetime.datetime.fromisoformat(data['captured_at'].replace('Z', '+00:00'))
    if timestamp.tzinfo is None or timestamp > datetime.datetime.now(datetime.timezone.utc):
        raise ValueError('capture timestamp must have timezone and not be in future')
    artifacts = data.get('artifacts')
    if not isinstance(artifacts, list) or not artifacts:
        raise ValueError('at least one screenshot or recording is required')
    for item in artifacts:
        path = Path(item['path'])
        if not path.is_absolute() or not path.is_file() or path.is_symlink():
            raise ValueError('artifact must be a regular absolute file')
        raw = path.read_bytes()
        decode_media(path, raw)
        if hashlib.sha256(raw).hexdigest() != item.get('sha256'):
            raise ValueError('artifact hash mismatch')
        link = urlparse(item.get('url', ''))
        if link.scheme != 'https' or not link.hostname or link.username or link.password:
            raise ValueError('user-accessible HTTPS evidence link required')
    return data


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--manifest', required=True)
    p.add_argument('--root', required=True)
    p.add_argument('--issue', required=True)
    p.add_argument('--head', required=True)
    a = p.parse_args()
    try:
        data = validate(a.manifest, a.issue, a.head, a.root)
    except (ValueError, KeyError, TypeError, OSError) as e:
        print('PR evidence FAIL: ' + str(e), file=sys.stderr)
        return 1
    if data['mode'] == 'unavailable':
        print('PR evidence UNAVAILABLE: ' + data['unavailable_reason'])
        print('Alternative validation records verified. Continue work; disclose no visual verification in draft PR. User review remains required.')
    else:
        print('PR evidence structure PASS; independently verify pixels, final diff and link access.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
