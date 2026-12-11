#!/usr/bin/env python3
"""Converte segmentos MCAP do Innoboat para CSV e imagens do Boat Tracker.

Não requer ROS2. Instale tools/requirements-mcap.txt antes de executar.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import re
import tempfile
import time
from datetime import datetime
from fractions import Fraction
from http.client import HTTPException
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

COLUMNS = [
    'mission_id', 'data', 'local', 'inicio', 'fim', 'timestamp', 'lat', 'lon',
    'ph', 'oxigenio_dissolvido', 'temperatura', 'turbidez', 'salinidade',
    'mono_p', 'multi_p', 'camera_r', 'camera_v', 'frame', 'frame_v', 'frame_r',
]
WATER_FIELDS = {
    'ph': 'ph', 'oxigenio_dissolvido': 'dissolved_oxygen',
    'temperatura': 'temperature', 'turbidez': 'turbidity', 'salinidade': 'salinity',
}


def duration(value: str) -> float:
    match = re.fullmatch(r'(\d+(?:\.\d+)?)([smh]?)', value.strip())
    if not match:
        raise argparse.ArgumentTypeError('use segundos ou duração como 0.5s, 5s, 1m')
    seconds = float(match[1]) * {'': 1, 's': 1, 'm': 60, 'h': 3600}[match[2]]
    if not math.isfinite(seconds) or seconds < 1e-9:
        raise argparse.ArgumentTypeError('a duração deve ser positiva e >= 1ns')
    return seconds


def gps_valid(msg) -> bool:
    return (msg.status.status >= 0 and math.isfinite(msg.latitude)
            and math.isfinite(msg.longitude) and -90 <= msg.latitude <= 90
            and -180 <= msg.longitude <= 180)


def number(value) -> str:
    return f'{value:.3f}' if math.isfinite(value) else ''


def resolve_local(lat: float, lon: float, cache_dir: Path) -> str:
    """Identifica a região do primeiro fix; falhas nunca impedem a conversão."""
    coordinates = f'{lat:.7f}, {lon:.7f}'
    fallback = f'GPS: {coordinates}'
    endpoint = os.environ.get('PHOTON_REVERSE_URL', 'https://photon.komoot.io/reverse')
    cache_key = hashlib.sha256(f'{endpoint}|{coordinates}'.encode()).hexdigest()
    cached = cache_dir / f'{cache_key}.txt'
    try:
        name = cached.read_text(encoding='utf-8').strip()
        if name:
            return ' '.join(name.split())
    except (OSError, UnicodeError):
        pass
    print('Identificando o local pelo GPS (Photon / OpenStreetMap)...', flush=True)
    query = urlencode({'lat': f'{lat:.7f}', 'lon': f'{lon:.7f}', 'limit': 1,
                       'radius': 5})
    try:
        request = Request(f'{endpoint}?{query}', headers={
            'User-Agent': 'BoatTracker-MCAP-Converter/1.0',
            'Accept': 'application/json',
        })
        with urlopen(request, timeout=5) as response:
            payload = json.loads(response.read(1_000_000))
        features = payload.get('features') if isinstance(payload, dict) else None
        feature = features[0] if isinstance(features, list) and features else None
        props = feature.get('properties') if isinstance(feature, dict) else None
        parts = []
        if isinstance(props, dict):
            for field in ('district', 'city', 'county', 'state', 'country'):
                value = props.get(field)
                if isinstance(value, str) and value.strip():
                    value = ' '.join(value.split())
                    if value not in parts:
                        parts.append(value)
            if not parts and isinstance(props.get('name'), str):
                parts = [' '.join(props['name'].split())]
        name = ', '.join(parts)
        if not name:
            raise ValueError('nenhuma região encontrada')
    except (OSError, ValueError, HTTPException) as exc:
        print(f'Aviso: local não identificado ({exc}); usando {fallback}.', flush=True)
        return fallback
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        cached.write_text(name, encoding='utf-8')
    except OSError:
        pass  # Um cache indisponível não invalida o nome obtido.
    return name


def write_csv(output: Path, rows: list[dict[str, str]]) -> None:
    """Publica apenas um CSV completo, sem substituir uma saída existente."""
    with tempfile.NamedTemporaryFile(mode='w', newline='', encoding='utf-8',
                                     dir=output.parent, prefix=f'.{output.name}.',
                                     suffix='.tmp', delete=False) as stream:
        temporary = Path(stream.name)
        try:
            writer = csv.DictWriter(stream, fieldnames=COLUMNS)
            writer.writeheader()
            writer.writerows(rows)
            stream.flush()
            # Link no mesmo filesystem: publicação atômica, falha se já existir.
            os.link(temporary, output)
        finally:
            temporary.unlink(missing_ok=True)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--mcap-path', type=Path, required=True,
                   help='Um arquivo .mcap ou pasta com segmentos de UMA missão')
    p.add_argument('--mission-id', required=True)
    p.add_argument('--out-dir', type=Path, default=Path('data'))
    p.add_argument('--intervalo', type=duration, default='5s')
    p.add_argument('--max-age', type=duration, default='5s',
                   help='Idade máxima dos sensores/imagens na amostra (padrão: 5s)')
    p.add_argument('--timezone', default='America/Sao_Paulo')
    p.add_argument('--topic-gps', default='/nav/fix')
    p.add_argument('--topic-water', default='/sonda')
    p.add_argument('--topic-depth', default='/altimetro', help='Range em metros -> mono_p')
    p.add_argument('--topic-image-front', default='/camera_1/video')
    p.add_argument('--topic-image-back', default='/camera_2/video')
    p.add_argument('--no-frames', action='store_true', help='Converte somente telemetria')
    p.add_argument('--jpeg-quality', type=int, choices=range(1, 101), default=85,
                   metavar='1-100')
    args = p.parse_args()
    if not re.fullmatch(r'[A-Za-z0-9_-]+', args.mission_id):
        p.error('--mission-id deve conter apenas letras ASCII, números, _ ou -')
    try:
        timezone = ZoneInfo(args.timezone)
    except ZoneInfoNotFoundError:
        p.error(f'fuso horário desconhecido: {args.timezone}')
    source = args.mcap_path
    paths = sorted(source.glob('*.mcap')) if source.is_dir() else [source]
    if not paths or any(not x.is_file() or x.suffix != '.mcap' for x in paths):
        p.error('nenhum arquivo .mcap válido encontrado')
    output = args.out_dir / f'missao-{args.mission_id}.csv'
    frames_dir = args.out_dir / 'frames' / args.mission_id
    if output.exists():
        p.error(f'CSV já existe: {output}; escolha outro --mission-id ou --out-dir')
    if frames_dir.exists() and any(frames_dir.iterdir()):
        print('Frames parciais encontrados. A conversão será reiniciada e os frames '
              'correspondentes serão regravados.', flush=True)
    try:
        from rosbags.highlevel import AnyReader
        if not args.no_frames:
            import av
    except ImportError as exc:
        p.error(f'dependência ausente: {exc}. Instale tools/requirements-mcap.txt')

    cameras = {} if args.no_frames else {
        args.topic_image_front: 'v', args.topic_image_back: 'r',
    }
    selected = [args.topic_gps, args.topic_water, args.topic_depth, *cameras]
    if len(set(selected)) != len(selected):
        p.error('cada função precisa de um tópico diferente')
    expected = {
        args.topic_gps: 'sensor_msgs/msg/NavSatFix',
        args.topic_water: 'innoboat_msgs/msg/WaterQuality',
        args.topic_depth: 'sensor_msgs/msg/Range',
        **{topic: 'foxglove_msgs/msg/CompressedVideo' for topic in cameras},
    }
    interval_ns = round(args.intervalo * 1e9)
    max_age_ns = round(args.max_age * 1e9)
    rows, sensors, images, decoders = [], {}, {}, {}
    last_sample = None
    decode_errors = 0
    first_fix = last_fix = None
    last_progress = time.monotonic()
    args.out_dir.mkdir(parents=True, exist_ok=True)

    # AnyReader mescla os segmentos pelo timestamp de gravação, mantendo o estado
    # dos sensores e dos decodificadores entre arquivos (inclusive GOPs de vídeo).
    with AnyReader(paths) as reader:
        connections = [c for c in reader.connections if c.topic in expected]
        counts = {topic: sum(c.msgcount for c in connections if c.topic == topic)
                  for topic in expected}
        if not counts[args.topic_gps]:
            p.error(f'GPS sem mensagens: {args.topic_gps}')
        for topic, count in counts.items():
            print(f'{topic}: {count} mensagens')
            if not count:
                print('  Aviso: os campos correspondentes ficarão vazios.')
        for c in connections:
            if c.msgtype != expected[c.topic]:
                p.error(f'{c.topic}: tipo {c.msgtype}; esperado {expected[c.topic]}')
        for c, timestamp_ns, raw in reader.messages(connections=connections):
            if time.monotonic() - last_progress >= 10:
                print(f'Convertendo... {len(rows)} leituras geradas.', flush=True)
                last_progress = time.monotonic()
            msg = reader.deserialize(raw, c.msgtype)
            if c.topic in cameras:
                codec = {'h264': 'h264', 'h265': 'hevc'}.get(msg.format)
                if codec is None:
                    p.error(f'vídeo não suportado: {msg.format}; esperado h264 ou h265')
                if c.topic not in decoders:
                    decoders[c.topic] = (codec, av.CodecContext.create(codec, 'r'))
                previous_codec, decoder = decoders[c.topic]
                if previous_codec != codec:
                    p.error(f'o codec mudou durante a gravação em {c.topic}')
                packet = av.Packet(bytes(msg.data))
                packet.pts = timestamp_ns
                packet.time_base = Fraction(1, 1_000_000_000)
                try:
                    decoded = decoder.decode(packet)
                except av.error.InvalidDataError:
                    # Segmentos isolados podem começar antes do próximo keyframe.
                    decode_errors += 1
                    continue
                for frame in decoded:
                    frame_ns = (int(frame.pts * frame.time_base * 1_000_000_000)
                                if frame.pts is not None else timestamp_ns)
                    images[c.topic] = (frame_ns, frame)
                continue
            if c.topic == args.topic_water:
                for column, field in WATER_FIELDS.items():
                    sensors[column] = (timestamp_ns, number(getattr(msg, field)))
                continue
            if c.topic == args.topic_depth:
                value = number(msg.range) if msg.min_range <= msg.range <= msg.max_range else ''
                sensors['mono_p'] = (timestamp_ns, value)
                continue
            if not gps_valid(msg):
                continue
            stamp = datetime.fromtimestamp(timestamp_ns / 1e9, timezone)
            if first_fix is None:
                first_fix = stamp
            last_fix = stamp
            if last_sample is not None and timestamp_ns - last_sample < interval_ns:
                continue
            last_sample = timestamp_ns
            row = dict.fromkeys(COLUMNS, '')
            row.update(timestamp=stamp.strftime('%Y-%m-%d %H:%M:%S'),
                       lat=f'{msg.latitude:.7f}', lon=f'{msg.longitude:.7f}')
            for column, (sensor_ns, value) in sensors.items():
                if 0 <= timestamp_ns - sensor_ns <= max_age_ns:
                    row[column] = value
            for topic, (frame_ns, frame) in images.items():
                if not 0 <= timestamp_ns - frame_ns <= max_age_ns:
                    continue
                side = cameras[topic]
                filename = f'{side}-{timestamp_ns}.jpg'
                frames_dir.mkdir(parents=True, exist_ok=True)
                frame.to_image().save(frames_dir / filename, quality=args.jpeg_quality)
                row[f'frame_{side}'] = f'frames/{args.mission_id}/{filename}'
                row[f'camera_{side}'] = 'OK'
            rows.append(row)

    if not rows:
        p.error('nenhum fix GPS válido encontrado')
    local = resolve_local(float(rows[0]['lat']), float(rows[0]['lon']),
                          args.out_dir / '.geocoding-cache')
    print(f'Local: {local}', flush=True)
    for row in rows:
        row.update(mission_id=args.mission_id, local=local,
                   data=first_fix.strftime('%Y-%m-%d'), inicio=first_fix.strftime('%H:%M'),
                   fim=last_fix.strftime('%H:%M'))
    write_csv(output, rows)
    print(f'{output}: {len(rows)} leituras; {first_fix.isoformat()} até {last_fix.isoformat()}')
    for side in cameras.values():
        print(f'Frames {side}: {sum(bool(row[f"frame_{side}"]) for row in rows)}')
    if decode_errors:
        print(f'Aviso: {decode_errors} pacotes de vídeo não decodificados (ex.: antes de keyframe).')


if __name__ == '__main__':
    main()
