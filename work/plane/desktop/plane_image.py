"""Portable recognition of the plane formation page, using exported templates."""

import base64
from zipfile import BadZipFile
from functools import cached_property, lru_cache
from itertools import combinations
import json
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageOps


ROOT = Path(__file__).resolve().parents[3]
SIZE = 74
PORTRAIT_ERROR_LIMIT = 2900


def _frame_side(warm, panel, shift):
    # The outside of a red or gold side is the blue panel, not portrait artwork.
    edge = (warm & np.roll(panel, shift, axis=1)).astype('uint8')
    if shift > 0:
        edge[:, :shift] = 0
    else:
        edge[:, shift:] = 0
    joined = cv2.morphologyEx(edge, cv2.MORPH_CLOSE, np.ones((9, 1), 'uint8'))
    vertical = cv2.morphologyEx(joined, cv2.MORPH_OPEN, np.ones((29, 1), 'uint8'))
    _, _, stats, _ = cv2.connectedComponentsWithStats(vertical)
    return np.asarray([(x if shift > 0 else x + w, y + h, h)
                       for x, y, w, h, _ in stats[1:] if w <= 8 and 30 <= h <= 111],
                      dtype=float).reshape(-1, 3)


def _aligned_positions(values, tolerance, votes):
    ordered = np.sort(values)
    groups = np.split(ordered, np.flatnonzero(np.diff(ordered) > tolerance) + 1)
    return np.array([np.median(g) for g in groups if len(g) >= votes])


def _frame_rows(lower_edge, edges, cols, width):
    # A lower border must have a nearby side. The most continuous row of
    # borders wins over isolated color from the artwork and names below.
    border_scores, side_support = [], []
    ys = np.arange(len(lower_edge)) + 1
    kernel = np.ones((2 * round(width * .05) + 1, 1), 'uint8')
    for x, sides in zip(cols, edges):
        stripe = lower_edge[:, round(x + .12 * width):round(x + .88 * width)]
        score = stripe.mean(axis=1).astype('float32')
        border_scores.append(cv2.dilate(score[:, None], kernel)[:, 0])
        # Keep the lower border close to the frame sides so the label below
        # the card cannot pull the crop down.
        side_support.append((abs(ys[:, None] - sides[:, 1]) <= .17 * width).any(axis=1))
    scores = np.asarray(border_scores).T * np.asarray(side_support).T
    has_border = scores >= .43
    peaks = np.flatnonzero((has_border[:, :3].sum(axis=1) >= 2) &
                          (has_border[:, 3:].sum(axis=1) >= 2))
    rows = []
    for y in sorted(peaks + 1, key=lambda y: -scores[y - 1].sum()):
        if all(abs(row - y) > width * .5 for row in rows):
            rows.append(y)
    return np.sort(rows)


def _near_frame_side(edges, x, bottom, tolerance):
    dy = abs(edges[:, 1] - bottom)
    nearby = edges[dy <= tolerance]
    if len(nearby):
        return min(nearby, key=lambda p: abs(p[1] - bottom) + .5 * abs(p[0] - x))
    return None


def _valid_row_spacing(rows, step):
    dy = np.diff(rows) / step
    return (len(rows) in (2, 6) and np.all((1.10 <= dy[::2]) & (dy[::2] <= 1.7))
            and np.all((1.55 <= dy[1::2]) & (dy[1::2] <= 2.9)))


def _side_supported_rows(lanes, card_w):
    # A weak horizontal edge can be recovered from co-aligned side endpoints.
    # Count columns, not edges: both sides of one card are only one vote.
    ends = np.concatenate([lane[:, 1] for lane in lanes])
    centers = _aligned_positions(ends, max(2, .07 * card_w), 4)
    rows = []
    for y in centers:
        support = [(abs(lane[:, 1] - y) <= .12 * card_w).any() for lane in lanes]
        if sum(support[:3]) >= 2 and sum(support[3:]) >= 2:
            rows.append(round(y))
    return np.asarray(rows)


def grid_boxes(a):
    height, width = a.shape[:2]
    r, g, b = a.astype('int16').transpose(2, 0, 1)
    warm = (r > 95) & (r > g + 20) & (r > b + 19)
    panel = (r < 116) & (b > r + 6) & (b >= g)
    left, right = (_frame_side(warm, panel, shift) for shift in (3, -3))
    invalid = '没有找到完整位面阵容：请保留双方各三列、前后两排的角色卡；整场需三组。'
    cols = _aligned_positions(left[:, 0], 8, 2)
    if 6 < len(cols) <= 16:
        # Artwork or the opposite edge of a card can contribute an extra
        # column. Accept only a unique pair of equally spaced triplets.
        candidates = []
        for choice in combinations(cols, 6):
            gaps = np.diff(choice)
            within = gaps[[0, 1, 3, 4]]
            spacing = np.median(within)
            if (34 <= spacing <= 100 and np.all(abs(within - spacing) <= .10 * spacing)
                    and 1.4 <= gaps[2] / spacing <= 3.2):
                candidates.append(choice)
        if len(candidates) == 1:
            cols = np.asarray(candidates[0])
    if len(cols) != 6:
        raise ValueError(invalid)
    dx = np.diff(cols)
    steps = dx[[0, 1, 3, 4]]
    step = np.median(steps)
    if not (34 <= step <= 100 and np.all(abs(steps - step) <= .10 * step)
            and 1.4 <= dx[2] / step <= 3.2):
        raise ValueError(invalid)
    offsets = np.arange(3) * step
    for start in (0, 3):
        triplet = cols[start:start+3]
        triplet[:] = np.median(triplet - offsets) + offsets

    expected_width = .93 * step
    xtol = .14 * step
    starts = [left[abs(left[:, 0] - x) <= xtol] for x in cols]
    ends = [right[abs(right[:, 0] - x - expected_width) <= xtol] for x in cols]
    measured = [np.median(edge[:, 0]) - x for x, edge in zip(cols, ends) if len(edge)]
    if len(measured) < 4:
        raise ValueError(invalid)
    card_w = np.median(measured)
    lower_edge = warm & np.roll(panel, -3, axis=0)
    lower_edge[-3:] = False
    lanes = [np.concatenate(pair) for pair in zip(starts, ends)]
    rows = _frame_rows(lower_edge, lanes, cols, card_w)
    recovered = not _valid_row_spacing(rows, step)
    if recovered:
        side_rows = _side_supported_rows(lanes, card_w)
        if (not _valid_row_spacing(side_rows, step) or len(side_rows) < len(rows)
                or any(not (abs(side_rows - y) <= .16 * card_w).any() for y in rows)):
            raise ValueError(invalid)
        rows = side_rows

    tol = .22 * card_w
    edges = np.concatenate(starts + ends)
    on_row = (abs(edges[:, 1, None] - rows) < tol).any(axis=1)
    # Do not return a single game from a partly cut-off multi-game screenshot.
    if len(rows) == 2 and (~on_row).sum() > max(6, .25 * on_row.sum()):
        raise ValueError(invalid)
    near_bottom = (abs(edges[:, 1, None] - rows) <= .11 * card_w).any(axis=1)
    tall = edges[near_bottom, 2]
    tall = tall[(.91 * card_w <= tall) & (tall <= 1.14 * card_w)]
    card_h = np.median(tall) if len(tall) >= 4 else card_w
    boxes = []
    for y in rows:
        for start in (0, 3):
            indexes = range(start, start + 3)
            sides = [(_near_frame_side(starts[j], cols[j], y, tol),
                      _near_frame_side(ends[j], cols[j] + card_w, y, tol)) for j in indexes]
            offsets = [edge[0] - cols[j] - offset for j, pair in zip(indexes, sides)
                       for edge, offset in zip(pair, (0, card_w)) if edge is not None]
            shift = np.median(offsets)
            spans = []
            for j, (lo, hi) in zip(indexes, sides):
                expected_x = cols[j] + shift
                # An outline from the portrait can look like a side, but it
                # cannot move one card out of the same three-column rhythm.
                if lo is not None and abs(lo[0] - expected_x) > .055 * card_w:
                    lo = None
                if hi is not None and abs(hi[0] - expected_x - card_w) > .055 * card_w:
                    hi = None
                x = lo[0] if lo is not None else (hi[0] - card_w if hi is not None else expected_x)
                x1 = hi[0] if hi is not None else x + card_w
                x, x1 = round(x), round(x1)
                if x < 0 or x1 > width or not .88 * card_w <= x1 - x <= 1.12 * card_w:
                    raise ValueError(invalid)
                spans.append((x, x1))
            # The three cards in this camp share one baseline. A broken
            # border cannot shift its own crop down into the name below it.
            radius = round(card_w * .17)
            a0, a1 = max(0, y - radius - 1), min(height, y + radius)
            scores = np.column_stack([lower_edge[a0:a1, x+5:x1-5].mean(axis=1) for x, x1 in spans])
            near_scores = cv2.dilate(scores, np.ones((3, 1), 'uint8'))
            merit = np.median(near_scores, axis=1) + .12 * scores.mean(axis=1)
            peak = len(merit) - 1 - int(np.argmax(merit[::-1]))
            if recovered and np.median(near_scores[peak]) < .43:
                ends_y = [edge[1] for pair in sides for edge in pair
                          if edge is not None and abs(edge[1] - y) <= .12 * card_w]
                if ends_y:
                    peak = round(np.median(ends_y)) - a0 - 1
            for (x, x1), score in zip(spans, scores.T):
                nearby = np.arange(max(0, peak - 2), min(len(score), peak + 3))
                best = nearby[-1 - np.argmax(score[nearby][::-1])]
                b0 = a0 + int(best if score[best] >= .35 else peak) + 1
                y0 = round(b0 - card_h)
                if y0 < 0 or b0 > height:
                    raise ValueError(invalid)
                boxes.append((x, y0, x1, b0))
    return boxes


def roster_icon_entries(catalog):
    # Both SS and SSS cards use their base hero ID in the plane roster.
    return tuple(sorted((row.get('ICON', ''), tid) for tid, row in catalog.tables['Hero'].items()
                        if 80500000 < tid < 80501000 or 80600000 < tid < 80601000))


@lru_cache(maxsize=1)
def _media():
    path = ROOT / 'data/plane-screenshot-templates.npz'
    try:
        with np.load(path, allow_pickle=False) as data:
            if data['version'].item() != 1:
                raise ValueError('unsupported template format')
            active = list(zip(data['names'].tolist(), data['ids'].tolist(), strict=True))
            images = data['rgb'].astype('float32')
            visible = data['visible']
            glyphs = {digit: [data[f'glyph_{digit}_{i}'].astype('float32') / 255
                              for i in range(count)]
                      for digit, count in enumerate(data['glyph_counts'].tolist())}
            skins = [(active[i][1], active[i][0], data[f'skin_{i}'])
                     for i in data['skin_indices'].tolist()]
    except (OSError, ValueError, KeyError, IndexError, BadZipFile):
        raise ValueError('位面截图识别资源缺失或损坏，请重新解压完整程序。') from None
    return active, images, visible, glyphs, skins


class _SkinScales:
    def __init__(self, sources):
        self.sources = sources

    @cached_property
    def variants(self):
        # These reference pixels are identical for every card and crop shift
        # in one read. Build the small half-size variants only if needed.
        sizes = [(w, h) for h in (54, 58, 62, 66, 69, 72, 76)
                 for w in (86, 94, 98, 106, 114, 122, 132, 144)]
        return [(tid, name, source, [(w, h, cv2.resize(source, (w // 2, h // 2),
                                                      interpolation=cv2.INTER_AREA))
                                     for w, h in sizes])
                for tid, name, source in self.sources]


def _skin_matches(target, skins, min_correlation):
    ranked = []
    height, width = target.shape[:2]
    # Screen out poor scales at half resolution, then score matches in full RGB.
    rough_target = cv2.resize(target, (width // 2, height // 2), interpolation=cv2.INTER_AREA)
    for tid, name, source, scales in skins.variants:
        candidate = None
        for w, h, rough in scales:
            if cv2.matchTemplate(rough, rough_target, cv2.TM_CCOEFF_NORMED).max() < .68:
                continue
            asset = cv2.resize(source, (w, h), interpolation=cv2.INTER_LINEAR)
            corr = cv2.matchTemplate(asset, target, cv2.TM_CCOEFF_NORMED)
            _, score, _, (x, y) = cv2.minMaxLoc(corr)
            if score >= min_correlation:
                patch = asset[y:y + height, x:x + width]
                mse = float(np.mean((patch.astype('float32') - target) ** 2))
                candidate = mse if candidate is None else min(candidate, mse)
        if candidate is not None:
            ranked.append((tid, name, candidate))
    return ranked


def _rank_portraits(ranked):
    by_hero = {}
    for match in sorted(ranked, key=lambda q: q[2]):
        by_hero.setdefault(match[0], match)
        if len(by_hero) == 3:
            break
    return list(by_hero.values())


def _portrait(tile, media):
    active, images, visible, _, skins = media
    scores = np.full(len(active), np.inf)
    denom = np.maximum(1, 3 * visible.sum(axis=(1, 2)))
    errors = np.empty_like(images)
    for inset in (2, 3):
        cut = tile.crop((inset, inset, SIZE - inset, SIZE - inset)).resize((64, 64), Image.Resampling.BILINEAR)
        a = np.asarray(cut, dtype='float32')
        np.subtract(images, a, out=errors)
        np.square(errors, out=errors)
        np.multiply(errors, visible[..., None], out=errors)
        costs = errors.sum(axis=(1, 2, 3)) / denom
        scores = np.minimum(costs, scores)
    ranked = [(tid, name, float(scores[i])) for i, (name, tid) in enumerate(active)]
    if float(scores.min()) > PORTRAIT_ERROR_LIMIT:
        # Skin images use a rectangular texture. Match the clean central part
        # of the card to possible placements in the rectangular artwork.
        target = np.ascontiguousarray(np.asarray(tile)[18:52, 20:64])
        ranked.extend(_skin_matches(target, skins, .87))
    return _rank_portraits(ranked)


def _clear_portrait_lead(ranked):
    first, second = ranked[:2]
    return second[2] - first[2] > 450 and first[2] < second[2] * .72


def _portrait_id(ranked):
    first = ranked[0]
    return first[0] if first[2] < PORTRAIT_ERROR_LIMIT and _clear_portrait_lead(ranked) else None


def _shifted_tile(image, box, dx, dy):
    x0, y0, x1, y1 = box
    moved = x0 + dx, y0 + dy, x1 + dx, y1 + dy
    if moved[0] < 0 or moved[1] < 0 or moved[2] > image.width or moved[3] > image.height:
        return None
    return image.crop(moved).resize((SIZE, SIZE), Image.Resampling.BILINEAR)


def _align_portrait(image, box, media, ranked):
    if _portrait_id(ranked) is not None:
        return ranked
    clear = _clear_portrait_lead(ranked)
    shifts = ((-1, 0), (1, 0), (0, -1), (0, 1))
    if not clear:
        shifts += ((0, -2), (0, 2))
    confirmed = []
    rival = np.inf
    for dx, dy in shifts:
        tile = _shifted_tile(image, box, dx, dy)
        if tile is None:
            continue
        retry = _portrait(tile, media)
        if _portrait_id(retry) is None:
            continue
        # Correct alignment only when it confirms the original leader.
        if retry[0][0] != ranked[0][0]:
            rival = min(rival, retry[0][2])
            continue
        confirmed.append(retry)
    if clear and confirmed and np.isinf(rival):
        return min(confirmed, key=lambda retry: retry[0][2])
    if not clear and len(confirmed) >= 2:
        first, second = sorted(confirmed, key=lambda retry: retry[0][2])[:2]
        if second[0][2] < .60 * rival and rival - second[0][2] >= 850:
            return first
    return ranked


def _skin_face(tile, ranked, skins):
    # Exclude the rank, level and green advancement overlay before comparing faces.
    target = np.ascontiguousarray(tile[20:48, 28:62])
    face = _skin_matches(target, skins, .87)
    adjusted = _rank_portraits(ranked + face)
    tid = _portrait_id(adjusted)
    if tid is None:
        return ranked
    if tid in {prev for prev, _, _ in ranked}:
        return adjusted
    # Rectangular skin art can be absent from the square portrait ranking.
    # Check the same skin in a shifted crop that stays clear of the green text.
    detail = np.ascontiguousarray(tile[23:46, 34:66])
    check = _skin_matches(detail, skins, .87)
    if check and min(check, key=lambda m: m[2])[0] == tid:
        return adjusted
    return ranked


def _advance(a, glyphs, *, bold=False):
    rr, gg, bb = a[34:62, :33].astype('float32').transpose(2, 0, 1)
    green = np.clip((gg - rr - 8) / 70, 0, 1) * np.clip((gg - bb + 18) / 35, 0, 1)
    kernel = np.ones((3, 3), 'uint8') if bold else None
    best = []
    for value, templates in glyphs.items():
        score = -1.
        for t in templates:
            if t.shape[0] <= green.shape[0] and t.shape[1] <= green.shape[1]:
                if bold:
                    t = .35 * t + .65 * cv2.dilate(t, kernel)
                found = cv2.matchTemplate(green, t, cv2.TM_CCOEFF_NORMED)[:, :5]
                strength = cv2.matchTemplate(green, t / t.sum(), cv2.TM_CCORR)[:, :found.shape[1]]
                found = np.where(strength >= .48, found, -1.)
                if bold:
                    # The plus sign anchors placement; put most of the weight on the digit itself.
                    split = round(t.shape[1] * .55)
                    digits = cv2.matchTemplate(green, t[:, split:], cv2.TM_CCOEFF_NORMED)
                    found = np.where(found >= .60, .20 * found + .80 * digits[:, split:split + found.shape[1]], -1.)
                score = max(score, float(found.max()))
        best.append((value, score))
    return sorted(best, key=lambda d: -d[1])[:3]


def _lime_advance(a, glyphs):
    # Green text stays distinct from cyan or green-and-blue portrait details.
    # A wide search is safe only when both the plus and its digit are visible.
    _, g, b = a[31:63, :33].astype('float32').transpose(2, 0, 1)
    lime = np.clip((g - b - 38) / 65, 0, 1)
    kernel = np.ones((3, 3), 'uint8')
    scores = []
    for value, templates in glyphs.items():
        best = -1.
        for t in templates:
            for scale in (.88, 1., 1.12):
                glyph = cv2.resize(t, None, fx=scale, fy=scale) if scale != 1. else t
                for ink in (glyph, .4 * glyph + .6 * cv2.dilate(glyph, kernel)):
                    whole = cv2.matchTemplate(lime, ink, cv2.TM_CCOEFF_NORMED)[:, :9]
                    strength = cv2.matchTemplate(lime, ink / ink.sum(), cv2.TM_CCORR)[:, :whole.shape[1]]
                    split = round(ink.shape[1] * .54)
                    digit = cv2.matchTemplate(lime, ink[:, split:], cv2.TM_CCOEFF_NORMED)
                    found = np.where((whole >= .52) & (strength >= .16),
                                     .37 * whole + .63 * digit[:, split:split + whole.shape[1]], -1.)
                    best = max(best, float(found.max()))
        scores.append((value, best))
    return sorted(scores, key=lambda p: -p[1])[:3]


def _advancement_shapes(glyphs):
    shapes = []
    for digit, variants in glyphs.items():
        for glyph in variants:
            # Include the antialiased edge around the narrow font strokes.
            blurred = cv2.GaussianBlur(np.pad(glyph, ((2, 2), (0, 1))), (5, 5), .64)
            split = round(glyph.shape[1] * .52)
            shapes.append((digit, blurred, split, blurred / blurred.sum()))
    return shapes


def _shape_advance(tile, shapes):
    r, g, b = tile[32:60, :34].astype('float32').transpose(2, 0, 1)
    # The dark green outline can have as much color contrast as the bright
    # strokes. Weight by green brightness to recover the shape inside it.
    ink = np.maximum(g - np.maximum(r, b), 0) * np.clip(g, 20, 180) / 130
    matches = {}
    for digit, glyph, split, weights in shapes:
        whole = cv2.matchTemplate(ink, glyph, cv2.TM_CCOEFF_NORMED)
        columns = whole.shape[1]
        plus = cv2.matchTemplate(ink, glyph[:, :split], cv2.TM_CCOEFF_NORMED)[:, :columns]
        suffix = cv2.matchTemplate(ink, glyph[:, split:], cv2.TM_CCOEFF_NORMED)[:, split:split + columns]
        strength = cv2.matchTemplate(ink, weights, cv2.TM_CCORR)
        scores = np.where((plus >= .45) & (strength >= 17), .16 * plus + .50 * whole + .34 * suffix, -1.)
        at = np.unravel_index(scores.argmax(), scores.shape)
        score = float(scores[at])
        if digit not in matches or score > matches[digit][0]:
            matches[digit] = (score, float(plus[at]), float(suffix[at]))
    ranked = sorted(matches.items(), key=lambda match: -match[1][0])
    _, (score, plus, suffix) = ranked[0]
    if score >= .72 and plus >= .70 and suffix >= .68 and score - ranked[1][1][0] >= .025:
        return [(digit, shape[0]) for digit, shape in ranked[:3]]
    return None


def _advance_value(ranked):
    value, score = ranked[0]
    return value if score >= .68 and score - ranked[1][1] >= .055 else None


def _align_advance(image, box, glyphs, expected):
    confirmed = []
    for dy in (-2, -1, 1, 2):
        tile = _shifted_tile(image, box, 0, dy)
        if tile is None:
            continue
        pixels = np.asarray(tile)
        ranked = _advance(pixels, glyphs, bold=True)
        value = _advance_value(ranked)
        if value is not None and value != expected:
            return None
        if value == expected:
            confirmed.append(ranked)
            continue
        # A digit can be close to different rivals in the ordinary, bold
        # and green-only masks. Require a joint lead against each rival.
        plain, lime = _advance(pixels, glyphs), _lime_advance(pixels, glyphs)
        modes = (plain, ranked, lime)
        if all(rows[0][0] == expected and rows[0][1] >= minimum
               for rows, minimum in zip(modes, (.59, .74, .76))):
            rivals = {digit for rows in modes for digit, _ in rows[1:]}
            gap = min(sum(weight * (rows[0][1] - dict(rows).get(digit, rows[-1][1]))
                          for weight, rows in zip((.2, .4, .4), modes)) for digit in rivals)
            if gap >= .05:
                confirmed.append(ranked)
    return max(confirmed, key=lambda ranked: ranked[0][1]) if len(confirmed) >= 2 else None


def _advance_consensus(plain, bold, lime):
    def margin(ranked):
        return ranked[0][1] - ranked[1][1]

    digit, score = bold[0]
    # A colored portrait can contaminate one mask. Confirm the same digit
    # using the outline and either the plain or the lime-only strokes.
    if score >= .76 and margin(bold) >= .022:
        if (plain[0][0] == digit and plain[0][1] >= .55 and margin(plain) >= .035
                or lime[0][0] == digit and lime[0][1] >= .64 and margin(lime) >= .04):
            return bold
    # Pale cyan artwork can drown out the green-on-red mask entirely.
    if plain[0][1] < .43 and bold[0][1] < .58 and lime[0][1] >= .79 and margin(lime) >= .035:
        return lime
    return None


def _confirm_advance(image, box, glyphs, plain, bold, lime):
    ranked = _advance_consensus(plain, bold, lime)
    if ranked is None:
        return None
    confirmed = 0
    for dx, dy in ((0, -1), (0, 1), (1, 0)):
        tile = _shifted_tile(image, box, dx, dy)
        if tile is None:
            continue
        a = np.asarray(tile)
        retry = _advance_consensus(_advance(a, glyphs), _advance(a, glyphs, bold=True), _lime_advance(a, glyphs))
        if retry is not None:
            if retry[0][0] != ranked[0][0]:
                return None
            confirmed += 1
    return ranked if confirmed >= 2 else None


@lru_cache(maxsize=1)
def _captured_glyphs():
    data = json.loads(Path(__file__).with_name('advancement-glyphs.json').read_text('ascii'))
    return tuple(np.frombuffer(base64.b64decode(raw), dtype='uint8').reshape(data['shape']).astype('float32') / 255
                 for raw in data['masks'])


def _captured_advance(tile, reads):
    # Use in-game strokes recovered across different portrait backgrounds.
    r, g, b = tile[37:58, :28].astype('float32').transpose(2, 0, 1)
    ink = np.clip((g - b - 30) / 90, 0, 1) * np.clip((g - r - 3) / 75, 0, 1)
    ranked = []
    for digit, glyph in enumerate(_captured_glyphs()):
        whole = cv2.matchTemplate(ink, glyph, cv2.TM_CCOEFF_NORMED)
        # A visible plus sign alone is not evidence of a readable digit.
        suffix = cv2.matchTemplate(ink, glyph[:, 10:], cv2.TM_CCOEFF_NORMED)[:, 10:10 + whole.shape[1]]
        score = .45 * whole + .55 * suffix
        best = np.unravel_index(score.argmax(), score.shape)
        ranked.append((digit, float(score[best]), float(whole[best]), float(suffix[best])))
    ranked.sort(key=lambda row: -row[1])
    digit, score, whole, suffix = ranked[0]
    if (score >= .75 and whole >= .72 and suffix >= .70 and score - ranked[1][1] >= .06
            and any(read[0][0] == digit and read[0][1] >= .50 for read in reads)):
        return [(value, match) for value, match, *_ in ranked[:3]]
    return None


_STAR = np.array([[int(c) for c in row] for row in (
    '000010000', '000111000', '000111000', '001111100', '111111111',
    '011111110', '000111000', '000110000', '000100000')], dtype='float32')


def _stars(a):
    rr, gg, bb = a[58:73].astype('float32').transpose(2, 0, 1)
    gold = np.clip((rr - 116) / 42, 0, 1) * np.clip((gg - bb - 18) / 34, 0, 1)
    gold = (gold * (rr >= gg - 5)).astype('float32')
    found = cv2.matchTemplate(gold, _STAR, cv2.TM_CCOEFF_NORMED)
    scores = [float(found[:6, max(0, x-6):x-1].max()) for x in (8, 19, 30, 41, 52, 63)]
    yes = [v >= .42 for v in scores]
    total = sum(yes)
    return (total if total and yes == [True] * total + [False] * (6-total) else None), scores


def _confirm_repeated_names(image, boxes, slots):
    if all(s['template_id'] is not None for s in slots):
        return

    def label(box):
        x0, _, x1, y1 = box
        width = x1 - x0
        bottom = y1 + round(.33 * width)
        if bottom > image.height:
            return None
        band = image.crop((x0 - 1, y1 + round(.04 * width), x1 + 1, bottom))
        r, g, b = np.asarray(band.resize((74, 20), Image.Resampling.BILINEAR),
                             dtype='float32').transpose(2, 0, 1)
        return np.ascontiguousarray(np.clip((r - np.maximum(g, b) - 25) / 95, 0, 1))

    # Use only labels whose portraits already passed on their own. A label
    # match confirms an image candidate; it does not identify a new hero alone.
    references = [(s['template_id'], label(box)) for box, s in zip(boxes, slots)
                  if s['template_id'] is not None]
    for box, slot in zip(boxes, slots):
        if slot['template_id'] is not None:
            continue
        tid, _, error = slot['recognition']['portrait'][0]
        if error >= PORTRAIT_ERROR_LIMIT:
            continue
        ink = label(box)
        if ink is None or np.count_nonzero(ink > .15) < 26:
            continue
        scores = {}
        for ref_id, ref in references:
            if ref is not None:
                score = float(cv2.matchTemplate(ref, ink[2:-2, 3:-3], cv2.TM_CCOEFF_NORMED).max())
                scores[ref_id] = max(scores.get(ref_id, -1.), score)
        rivals = [score for ref_id, score in scores.items() if ref_id != tid]
        score = scores.get(tid, -1.)
        if score >= .86 and score - max(rivals, default=0.) >= .12:
            slot['template_id'] = tid
            slot['recognition']['repeated_name_score'] = score


class UnreadableCard(ValueError):
    def __init__(self, slot, field):
        super().__init__(field)
        self.slot = slot
        self.field = field


class MissingGame(ValueError):
    pass


def recognize_image(image, *, media=None, strict_numbers=False, game=None):
    image = ImageOps.exif_transpose(image).convert('RGB')
    if image.width < 250 or image.height < 150 or image.height > 4 * image.width:
        raise ValueError('截图太小或比例不符，无法识别位面阵容。')
    resize = 604 / image.width
    normal = image.resize((604, round(image.height * resize)), Image.Resampling.LANCZOS) if resize != 1 else image
    pixels = np.asarray(normal)
    boxes = grid_boxes(pixels)
    first = 0
    if game is not None:
        if type(game) is not int or game not in (1, 2, 3):
            raise ValueError('无效的小局编号。')
        first = (game - 1) * 12
        if len(boxes) < first + 12:
            raise MissingGame(game)
        boxes = boxes[first:first + 12]
    if media is None:
        media = _media()
    advancement_shapes = _advancement_shapes(media[3])
    media = (*media[:4], _SkinScales(media[4]))
    slots = []
    for i, box in enumerate(boxes, start=first):
        row, column = divmod(i, 6)
        location = dict(camp=1 + column // 3, team=1 + row // 2, position=(row % 2) * 3 + column % 3)
        crop = normal.crop(box).resize((SIZE, SIZE), Image.Resampling.BILINEAR)
        a = np.asarray(crop)
        nums = _shape_advance(a, advancement_shapes)
        if nums is None:
            nums = _advance(a, media[3])
            advancement = _advance_value(nums)
        else:
            advancement = nums[0][0]
        if advancement is None:
            bold_nums = _advance(a, media[3], bold=True)
            value = _advance_value(bold_nums)
            if value is not None and value == nums[0][0]:
                nums, advancement = bold_nums, value
        if advancement is None:
            lime_nums = _lime_advance(a, media[3])
            value = _advance_value(lime_nums)
            if value is not None:
                nums, advancement = lime_nums, value
            elif nums[0][0] == bold_nums[0][0] == lime_nums[0][0]:
                aligned = _align_advance(normal, box, media[3], nums[0][0])
                if aligned is not None:
                    nums, advancement = aligned, aligned[0][0]
            if advancement is None:
                confirmed = _confirm_advance(normal, box, media[3], nums, bold_nums, lime_nums)
                if confirmed is None:
                    confirmed = _captured_advance(a, (nums, bold_nums, lime_nums))
                if confirmed is not None:
                    nums, advancement = confirmed, confirmed[0][0]
        star, star_scores = _stars(a)
        if strict_numbers and (advancement is None or star is None):
            raise UnreadableCard(location, 'advancement' if advancement is None else 'star')
        ranked = _align_portrait(normal, box, media, _portrait(crop, media))
        tid = _portrait_id(ranked)
        if tid is None:
            ranked = _skin_face(a, ranked, media[4])
            tid = _portrait_id(ranked)
        slots.append(dict(**location,
                          template_id=tid, star=star, advancement=advancement,
                          source_rect=tuple(round(x / resize) for x in box),
                          candidates=[q[0] for q in ranked],
                          recognition=dict(portrait=ranked, advancement=nums, star=star_scores)))
    _confirm_repeated_names(normal, boxes, slots)
    return dict(image=image, slots=slots)
