#!/usr/bin/env python3
"""
Order a whole folder so look-alike images sit next to each other ("Similar"
sort). Unlike ai_similar.py, there's no reference image: every image is
compared with every other one.

Similarity of a pair = 0.5 * look + 0.5 * content
  look    — colour histogram + dhash structure, same formula as ai_similar.py
  content — CLIP image-embedding cosine, rescaled so unrelated pictures read
            near 0 (skipped, look-only, if torch/open_clip aren't installed)

Ordering is a greedy chain: start at the first image (input order), keep
stepping to the most similar image not yet placed. When the best remaining
match drops below GROUP_THRESHOLD, a new group starts at the next unplaced
image in input order — so groups still follow the folder's natural order.

Reads JSON from stdin:
  {"imagePaths": [...]}            (in the order the user currently sees)

Writes JSON lines to stdout:
  {"status": "..."}
  {"scanning": "path"}
  {"result": {
      "order":       [path, ...],        # new display order
      "scores":      {path: 0..1, ...},  # similarity to the image placed before it
      "groupStarts": [path, ...],        # first image of each group (no score)
      "groups":      int,
      "usedClip":    bool
  }}
  {"error": "..."}
"""
import sys
import json

_OUT = sys.stdout
sys.stdout = sys.stderr

import ai_similar  # noqa: E402  (shares the look features: histogram + dhash)

# Tuned on a 1.7k-frame anime episode: 0.6 let one chain drift through 500+
# frames; 0.75 keeps each group to one shot/scene (largest ~38).
GROUP_THRESHOLD = 0.75   # below this, the next image starts a new group
LOOK_WEIGHT = 0.5
CLIP_WEIGHT = 0.5
# CLIP cosine between unrelated frames of the same show sits around 0.6;
# fold that baseline to 0 so the content half doesn't inflate every pair.
CLIP_FLOOR = 0.60
CLIP_BATCH = 32


def emit(obj):
    _OUT.write(json.dumps(obj) + '\n')
    _OUT.flush()


def look_features(paths):
    """(valid index list, histogram matrix, dhash bit matrix)."""
    import numpy as np
    valid, hists, bits = [], [], []
    for i, p in enumerate(paths):
        emit({'scanning': str(p)})
        d = ai_similar.describe(p)
        if d is None:
            continue
        hist, h = d
        valid.append(i)
        hists.append(hist)
        bits.append([(h >> b) & 1 for b in range(ai_similar.HASH_SIZE * ai_similar.HASH_SIZE)])
    return valid, np.asarray(hists, dtype=np.float32), np.asarray(bits, dtype=np.float32)


def look_matrix(H, B):
    """Pairwise look similarity (N×N), matching ai_similar.similarity()."""
    import numpy as np
    n = H.shape[0]
    color = np.empty((n, n), dtype=np.float32)
    chunk = max(1, 4_000_000 // max(1, n * H.shape[1]))
    for s in range(0, n, chunk):
        color[s:s + chunk] = np.minimum(H[s:s + chunk, None, :], H[None, :, :]).sum(axis=2)
    nbits = B.shape[1]
    hamming = B @ (1 - B).T + (1 - B) @ B.T
    match = 1.0 - hamming / nbits
    struct = np.clip((match - 0.5) * 2.0, 0.0, 1.0)
    return ai_similar.COLOR_WEIGHT * color + ai_similar.STRUCT_WEIGHT * struct


def clip_matrix(paths):
    """Pairwise rescaled CLIP similarity, or None if CLIP isn't available."""
    try:
        import torch
        import open_clip
    except ImportError:
        return None
    import numpy as np
    from PIL import Image

    emit({'status': 'Loading CLIP model (first run may download ~150MB)…'})
    model, _, preprocess = open_clip.create_model_and_transforms('ViT-B-32', pretrained='openai')
    device = 'mps' if torch.backends.mps.is_available() else 'cpu'
    model = model.to(device).eval()

    n = len(paths)
    feats = np.zeros((n, 512), dtype=np.float32)
    emit({'status': f'Understanding content of {n} images…'})
    for s in range(0, n, CLIP_BATCH):
        batch, idx = [], []
        for i in range(s, min(n, s + CLIP_BATCH)):
            emit({'scanning': str(paths[i])})
            try:
                with Image.open(paths[i]) as pil:
                    batch.append(preprocess(pil.convert('RGB')))
                idx.append(i)
            except Exception:
                pass
        if not batch:
            continue
        with torch.no_grad():
            f = model.encode_image(torch.stack(batch).to(device)).float()
            f = f / (f.norm(dim=-1, keepdim=True) + 1e-9)
        feats[idx] = f.cpu().numpy()

    cos = feats @ feats.T
    return np.clip((cos - CLIP_FLOOR) / (1.0 - CLIP_FLOOR), 0.0, 1.0)


def chain_order(S):
    """Greedy most-similar-next chain over similarity matrix S."""
    import numpy as np
    n = S.shape[0]
    placed = np.zeros(n, dtype=bool)
    order, link, starts = [], {}, []
    next_start = 0
    cur = None
    while len(order) < n:
        if cur is not None:
            row = np.where(placed, -1.0, S[cur])
            j = int(row.argmax())
            if row[j] >= GROUP_THRESHOLD:
                placed[j] = True
                order.append(j)
                link[j] = float(row[j])
                cur = j
                continue
        while placed[next_start]:
            next_start += 1
        cur = next_start
        placed[cur] = True
        order.append(cur)
        starts.append(cur)
    return order, link, starts


def run(paths):
    import numpy as np
    n = len(paths)
    if n == 0:
        emit({'result': {'order': [], 'scores': {}, 'groupStarts': [], 'groups': 0, 'usedClip': False}})
        return

    emit({'status': f'Reading colours and layout of {n} images…'})
    valid, H, B = look_features(paths)
    if not valid:
        emit({'error': 'None of these images could be read.'})
        return
    vpaths = [paths[i] for i in valid]

    S = look_matrix(H, B)
    C = clip_matrix(vpaths)
    used_clip = C is not None
    if used_clip:
        S = LOOK_WEIGHT * S + CLIP_WEIGHT * C

    emit({'status': 'Grouping look-alike images…'})
    order, link, starts = chain_order(S)

    out_order = [str(vpaths[i]) for i in order]
    scores = {str(vpaths[i]): round(v, 4) for i, v in link.items()}
    group_starts = [str(vpaths[i]) for i in starts]

    # Unreadable images go last, each on its own.
    valid_set = set(valid)
    for i in range(n):
        if i not in valid_set:
            out_order.append(str(paths[i]))
            group_starts.append(str(paths[i]))

    emit({'result': {
        'order': out_order,
        'scores': scores,
        'groupStarts': group_starts,
        'groups': len(group_starts),
        'usedClip': used_clip,
    }})


def main():
    try:
        args = json.loads(sys.stdin.read())
        paths = args.get('imagePaths', [])
    except Exception as e:
        emit({'error': f'bad input: {e}'})
        sys.exit(1)
    try:
        run(paths)
    except Exception as e:
        emit({'error': str(e)})
        sys.exit(1)


if __name__ == '__main__':
    main()
