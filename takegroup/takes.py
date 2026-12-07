"""Typed take conclusions and take-manifest validation for two-frame groups."""

from source.silence import parse_source_conclusion


def parse_take_conclusion(body: object):
    # Take frames reuse the sample/silence conclusion shape of ordinary sends.
    return parse_source_conclusion(body)


def parse_takes(takes: object) -> list[dict]:
    if not isinstance(takes, list) or not takes:
        raise ValueError('takes must be a non-empty array')
    manifest = []
    take_ids = set()
    for item in takes:
        if not isinstance(item, dict) or item.keys() != {'take_id', 'frames'}:
            raise ValueError('each take must contain take_id and frames')
        take_id = item['take_id']
        if not isinstance(take_id, str) or not take_id.strip():
            raise ValueError('take_id must be a non-empty string')
        if take_id in take_ids:
            raise ValueError(f'duplicate take_id: {take_id}')
        frames = item['frames']
        if not isinstance(frames, list) or len(frames) != 2:
            raise ValueError('each take must carry exactly two frames in order')
        parsed_frames = [parse_take_conclusion(frame) for frame in frames]
        take_ids.add(take_id)
        manifest.append({'take_id': take_id, 'frames': [c.as_json() for c in parsed_frames]})
    return manifest


def take_index(manifest: list[dict]) -> dict[str, list[dict]]:
    return {item['take_id']: item['frames'] for item in manifest}


def frame_conclusion(manifest: list[dict], take_id: str, offset: int) -> dict:
    return take_index(manifest)[take_id][offset]
