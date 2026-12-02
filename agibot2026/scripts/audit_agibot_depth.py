#!/usr/bin/env python3
"""只读检查 AgiBot v2.1 原生深度；报告写入独立的 /tmp 目录。"""

import argparse
import csv
import json
import os
import sys
import tempfile
from collections import Counter
from pathlib import Path

import av
import numpy as np


ROOT = Path('/mnt/nas_platform/agibot_world_2026')
CATEGORIES = ('ImitationLearning', 'ReinforcementLearning', 'RichInteraction')
GRAY16 = {'gray16be', 'gray16le'}
FIELDS = (
    'task', 'subset', 'episode', 'camera', 'status', 'metadata_findings', 'pixel_findings',
    'mode', 'declared_hwc', 'pix_fmt', 'declared_frames', 'inspected_frames', 'first_pts_s',
    'last_pts_s', 'min_raw', 'max_raw', 'zero_ratio', 'all_zero_frames', 'flat_nonzero_frames',
    'video', 'info_json', 'error',
)


def subdirs(path):
    """跳过隐藏目录和目录链接，不进入视频或 Parquet 载荷树。"""
    with os.scandir(path) as entries:
        return sorted(Path(e.path) for e in entries if not e.name.startswith('.') and e.is_dir(follow_symlinks=False))


def scopes(task, subset_depth=3):
    """只查显式元数据位置；也兼容任务下的 PolicyRollout 等包裹层。"""
    stack = [(task, 0)]
    while stack:
        folder, depth = stack.pop()
        found = [p for p in (folder / 'meta/info.json', folder / 'data/meta/info.json') if p.is_file()]
        if found:
            yield folder, found
        elif depth < subset_depth:
            stack.extend((p, depth + 1) for p in reversed(subdirs(folder)) if p.name not in {'data', 'meta', 'videos'})


def read_rows(path):
    """按行读 JSONL，不把重复 episode 变成静默覆盖。"""
    rows = {}
    with path.open(encoding='utf-8') as stream:
        for line_no, line in enumerate(stream, 1):
            if not line.strip():
                continue
            row = json.loads(line)
            key = row.get('episode_index')
            if type(key) is not int or key < 0 or key in rows:
                raise ValueError(f'{path.name}:{line_no} 的 episode_index 无效或重复')
            rows[key] = row
    return rows


def depth_features(info):
    """支持 LeRobot 新旧深度标志；名称只用于发现没声明深度的可疑视频。"""
    for key, feature in sorted(info['features'].items()):
        if feature.get('dtype') != 'video':
            continue
        new, old = feature.get('info') or {}, feature.get('video_info') or {}
        flags = [deck[k] for deck, k in ((new, 'is_depth_map'), (new, 'video.is_depth_map'), (old, 'video.is_depth_map')) if k in deck]
        if any(value is True for value in flags) or key.endswith('_depth') or key.endswith('.depth'):
            yield key, feature, flags


def resolve_video(root, info, episode, camera):
    """依据真实集号和 v2.1 声明定位文件，不按文件列表顺序猜配对。"""
    chunk_size = info['chunks_size']
    if type(chunk_size) is not int or chunk_size <= 0:
        raise ValueError('chunks_size 无效')
    rel = Path(info['video_path'].format(episode_index=episode, episode_chunk=episode // chunk_size, video_key=camera))
    path = (root / rel).resolve()
    if rel.is_absolute() or '..' in rel.parts or not path.is_relative_to(root) or path.suffix.lower() != '.mp4':
        raise ValueError(f'视频引用越界或非 MP4: {rel}')
    return path


def metadata_findings(feature, flags, stats):
    """元数据错误独立记录，不能据此判断实际深度像素有效或无效。"""
    issues = []
    shape = feature.get('shape')
    if not isinstance(shape, list) or len(shape) != 3 or shape[2] != 1:
        issues.append('depth_shape_not_one_channel')
    if not any(v is True for v in flags):
        issues.append('no_true_depth_marker')
    if (any(type(v) is not bool for v in flags) or (True in flags and False in flags)):
        issues.append('conflicting_or_invalid_depth_markers')
    if not isinstance(stats, dict):
        return issues + ['depth_stats_missing']
    count = stats.get('count')
    if not isinstance(count, list) or len(count) != 1 or type(count[0]) is not int or count[0] <= 0:
        issues.append('depth_stats_count_nonpositive_or_invalid')
    for name in ('min', 'max', 'mean', 'std'):
        try:
            arr = np.asarray(stats.get(name), dtype=float)
        except (ValueError, TypeError, OverflowError):
            arr = np.empty(0)
        if arr.shape != (1, 1, 1) or not np.isfinite(arr).all():
            issues.append('depth_stats_shape_or_values_invalid')
            break
    return issues


def frames_to_check(container, stream, samples):
    """全扫走顺序解码，抽样按流 PTS 首中尾寻址；没有时间依据不假装抽样完成。"""
    if not samples:
        yield from container.decode(stream)
        return
    if stream.duration is None or not stream.time_base or stream.duration <= 0:
        raise ValueError('视频没有可用的流时长，使用 --all-frames')
    start = stream.start_time or 0
    offsets = sorted({start + (stream.duration - 1) * i // (samples - 1) for i in range(samples)})
    seen = set()
    for target in offsets:
        container.seek(target, stream=stream, backward=True, any_frame=False)
        selected = None
        for frame in container.decode(stream):
            if frame.pts is not None:
                selected = frame
                if frame.pts >= target:
                    break
        if selected is None:
            raise ValueError(f'无法在流内 PTS={target} 的位置读取深度帧')
        if selected.pts not in seen:
            seen.add(selected.pts)
            yield selected


def inspect_video(row, feature, samples, zero_threshold):
    """只看单通道 16 位的原始数值，不转 RGB、压成 8 位或换算成毫米。"""
    zero_pixels = pixels = zero_frames = flat_frames = frame_count = 0
    low, high = 65535, 0
    first, last = None, None
    with av.open(row['video'], mode='r', format='mp4') as container:
        if len(container.streams.video) != 1:
            raise ValueError('深度文件必须恰好有一路视频')
        stream = container.streams.video[0]
        pix_fmt = stream.codec_context.pix_fmt
        row['pix_fmt'] = pix_fmt
        if pix_fmt not in GRAY16:
            raise ValueError(f'不支持的原生深度像素格式 {pix_fmt!r}，未按灰度值强制读取')
        shape = feature.get('shape')
        active = (stream.codec_context.height, stream.codec_context.width)
        if not isinstance(shape, list) or tuple(shape[:2]) != active:
            row['metadata_findings'].append('depth_resolution_mismatch')
        for frame in frames_to_check(container, stream, samples):
            if frame.format.name not in GRAY16 or (frame.height, frame.width) != active:
                raise ValueError('解码过程中像素格式或分辨率不一致')
            # 16 位灰度只做字节序规范化；保留每个像素的 16 位整数，不降低位深。
            raw = frame.to_ndarray(format='gray16le')
            if raw.ndim != 2 or not np.issubdtype(raw.dtype, np.unsignedinteger) or raw.dtype.itemsize != 2:
                raise ValueError(f'未得到 16 位单通道像素，实际为 {raw.shape} {raw.dtype}')
            small, large = int(raw.min()), int(raw.max())
            low, high = min(low, small), max(high, large)
            pixels += raw.size
            zero_pixels += raw.size - int(np.count_nonzero(raw))
            zero_frames += large == 0
            flat_frames += small == large and large != 0
            frame_count += 1
            if frame.pts is not None and frame.time_base:
                current = float(frame.pts * frame.time_base)
                first = current if first is None else min(first, current)
                last = current if last is None else max(last, current)
    if not frame_count:
        raise ValueError('没有读到深度帧')
    zero_ratio = zero_pixels / pixels
    row.update(inspected_frames=frame_count, first_pts_s=first, last_pts_s=last, min_raw=low, max_raw=high,
               zero_ratio=round(zero_ratio, 8), all_zero_frames=zero_frames, flat_nonzero_frames=flat_frames)
    bad = row['pixel_findings']
    if zero_frames == frame_count:
        bad.append('all_inspected_frames_zero')
    elif zero_frames:
        bad.append('some_inspected_frames_zero')
    if flat_frames == frame_count:
        bad.append('all_inspected_frames_spatially_flat_nonzero')
    if zero_threshold is not None and zero_ratio >= zero_threshold and zero_frames < frame_count:
        bad.append('zero_ratio_at_or_above_threshold')
    if not samples and type(row['declared_frames']) is int and frame_count != row['declared_frames']:
        bad.append('decoded_frame_count_mismatch')


def audit_subset(task, scope, info_path, args):
    """每个 episode/相机单独报错，坏文件不会阻止后续检查。"""
    if not info_path.resolve(strict=True).is_relative_to(scope.resolve(strict=True)):
        raise ValueError('info.json 链接指向子集范围外')
    with info_path.open(encoding='utf-8') as file:
        info = json.load(file)
    if info.get('codebase_version') != 'v2.1':
        raise ValueError(f'本脚本只检查 LeRobot v2.1；实际 {info.get("codebase_version")!r}')
    meta = info_path.parent
    root = meta.parent.resolve(strict=True)
    rows = read_rows(meta / 'episodes.jsonl')
    stats_path = meta / 'episodes_stats.jsonl'
    stats_error = ''
    try:
        stats = read_rows(stats_path) if stats_path.is_file() else {}
    except (OSError, ValueError, AttributeError) as error:
        stats = {}
        stats_error = str(error)
    cameras = list(depth_features(info))
    if not cameras:
        raise ValueError('没有深度标志或深度相机名可供检查')
    for eid, episode in sorted(rows.items()):
        if args.episode and eid not in args.episode:
            continue
        episode_stats = stats.get(eid, {}).get('stats')
        for camera, feature, flags in cameras:
            row = dict(task=task.name, subset=str(scope.relative_to(task)), episode=eid, camera=camera,
                       mode='full' if args.all_frames else 'sample', declared_hwc=feature.get('shape'),
                       declared_frames=episode.get('length'), info_json=str(info_path), pixel_findings=[])
            row['metadata_findings'] = metadata_findings(feature, flags, episode_stats.get(camera) if isinstance(episode_stats, dict) else None)
            if stats_error:
                row['metadata_findings'].append('depth_stats_file_unreadable')
                row['error'] = stats_error
            try:
                row['video'] = str(resolve_video(root, info, eid, camera))
                inspect_video(row, feature, None if args.all_frames else args.sample_frames, args.zero_ratio)
            except (OSError, ValueError, KeyError, RuntimeError, TypeError, av.FFmpegError) as error:
                row['status'], row['error'] = 'unverified', str(error)
            else:
                row['status'] = ('pixel_suspect' if row['pixel_findings'] else
                                 'metadata_only' if row['metadata_findings'] else 'no_findings_in_inspected_frames')
            for key in ('metadata_findings', 'pixel_findings'):
                row[key] = ';'.join(row[key])
            yield row


def audit(args):
    """输出所有集及异常子集清单，同时保留没能完成检查的范围和原因。"""
    root = args.root.resolve(strict=True)
    out = Path(tempfile.mkdtemp(prefix='agibot-depth-report.', dir='/tmp'))
    counts = Counter()
    problems = []
    with (
        (out / 'episodes.tsv').open('w', encoding='utf-8', newline='') as all_rows,
        (out / 'findings.tsv').open('w', encoding='utf-8', newline='') as found,
        (out / 'pixel_suspects.tsv').open('w', encoding='utf-8', newline='') as pixel_rows,
    ):
        writer = csv.DictWriter(all_rows, FIELDS, dialect='excel-tab')
        findings = csv.DictWriter(found, FIELDS, dialect='excel-tab')
        suspects = csv.DictWriter(pixel_rows, FIELDS, dialect='excel-tab')
        writer.writeheader()
        findings.writeheader()
        suspects.writeheader()
        for category in CATEGORIES:
            base = root / category
            if not base.is_dir():
                continue
            for scene in subdirs(base):
                for task in subdirs(scene):
                    if not task.name.startswith('task_') or (args.task and task.name not in args.task):
                        continue
                    print('检查:', task.relative_to(root), file=sys.stderr, flush=True)
                    selected = False
                    for scope, paths in scopes(task):
                        if args.subset and scope.name not in args.subset:
                            continue
                        selected = True
                        if len(paths) != 1:
                            problems.append((str(scope), '有两份 info.json，未选择数据根'))
                            continue
                        try:
                            any_episode = False
                            for row in audit_subset(task, scope, paths[0], args):
                                any_episode = True
                                writer.writerow(row)
                                counts[row['status']] += 1
                                if row['status'] != 'no_findings_in_inspected_frames':
                                    findings.writerow(row)
                                if row['status'] == 'pixel_suspect':
                                    suspects.writerow(row)
                            if not any_episode:
                                problems.append((str(scope), '无匹配的 episode'))
                        except (OSError, ValueError, KeyError, AttributeError, TypeError) as error:
                            problems.append((str(scope), str(error)))
                    if not selected:
                        problems.append((str(task), '没有匹配且可读的 v2.1 子集元数据'))
    with (out / 'unscanned_scopes.tsv').open('w', encoding='utf-8', newline='') as skipped:
        writer = csv.writer(skipped, dialect='excel-tab')
        writer.writerow(('scope', 'reason'))
        writer.writerows(problems)
    print('报告目录:', out, flush=True)
    print('episode × 深度相机:', dict(sorted(counts.items())), '| 未扫范围:', len(problems), flush=True)
    return 0 if counts else 2


def main():
    """只运行显式指定范围；不修改 NAS，不做迁移、重编码或标定。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=ROOT, help='数据集根；默认 NAS AgiBot World 2026 根')
    parser.add_argument('--task', '-task', action='append', help='例如 task_3401 或 3401；all 表示全部实采任务')
    parser.add_argument('--subset', action='append', help='例如 372890_399007；可重复')
    parser.add_argument('--episode', action='append', type=int, help='子集内的 episode_index；可重复')
    parser.add_argument('--zero-ratio', type=float, help='可选；零像素比例达到这个值也标为可疑，例如 0.99')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--sample-frames', type=int, default=9, help='每路抽查的目标帧数，默认 9')
    mode.add_argument('--all-frames', action='store_true', help='逐帧全扫，NAS 流量和用时更高')
    args = parser.parse_args()
    if args.sample_frames < 2 or any(i < 0 for i in args.episode or []):
        parser.error('--sample-frames 至少为 2，--episode 必须非负')
    if args.zero_ratio is not None and not 0 < args.zero_ratio <= 1:
        parser.error('--zero-ratio 必须大于 0 且小于等于 1')
    if args.task and 'all' in args.task:
        if len(args.task) != 1:
            parser.error('--task all 不能和其他 taskID 同时使用')
        args.task = None
    elif args.task:
        args.task = {s if s.startswith('task_') else f'task_{s}' for s in args.task}
    if args.all_frames and not args.task:
        parser.error('逐帧全扫须用 --task 限定任务范围')
    return audit(args)


if __name__ == '__main__':
    raise SystemExit(main())
