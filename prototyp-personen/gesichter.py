"""Gesichter finden, vergleichen und gruppieren. Laeuft vollstaendig lokal."""
import os

import cv2
import numpy as np
from PIL import Image, ImageOps

_DETECTOR = 'face_detection_yunet_2023mar.onnx'
_RECOGNIZER = 'face_recognition_sface_2021dec.onnx'

_MAX_SIDE = 2400        # so gross wird ein Foto hoechstens geladen
_DETECT_SIDES = (1280, 640, 240)   # klein findet sehr grosse Gesichter zuverlaessiger
_MIN_SCORE = 0.7
_MIN_FACE = 32          # Kantenlaenge in Pixeln, darunter ist Vergleichen Raten

# Mittlere Kosinus-Aehnlichkeit, ab der Gesichter dieselbe Person sind. Streng,
# weil zwei Gruppen zusammenzufuehren leichter ist, als eine zu entwirren: bei
# 0.40 landeten im Test mit fremden Schnappschuessen 72 Gesichter falsch, hier 3.
SAME_PERSON = 0.55


def load_photo(path, max_side=_MAX_SIDE):
    """Foto aufrecht als RGB. PIL statt cv2.imread: Umlaute im Pfad, HEIC."""
    with Image.open(path) as img:
        img.draft('RGB', (max_side, max_side))
        img = ImageOps.exif_transpose(img).convert('RGB')
        img.thumbnail((max_side, max_side))
        return img


class FaceEngine:
    def __init__(self, model_dir):
        # Modelle als Puffer laden: OpenCV kommt unter Windows mit Umlauten
        # im Pfad nicht zurecht.
        def read(name):
            with open(os.path.join(model_dir, name), 'rb') as f:
                return np.frombuffer(f.read(), np.uint8)
        empty = np.zeros(0, np.uint8)
        self._detector = cv2.FaceDetectorYN.create(
            'onnx', read(_DETECTOR), empty, (320, 320), _MIN_SCORE, 0.3, 500)
        self._recognizer = cv2.FaceRecognizerSF.create(
            'onnx', read(_RECOGNIZER), empty)

    def faces(self, img):
        """[(box, feature)] fuer ein PIL-Bild; box = (x, y, w, h), feature normiert."""
        bgr = cv2.cvtColor(np.asarray(img), cv2.COLOR_RGB2BGR)
        found = []
        for side in _DETECT_SIDES:
            for row in self._detect(bgr, side):
                if min(row[2], row[3]) < _MIN_FACE:
                    continue
                if all(_overlap(row, other) < 0.4 for other in found):
                    found.append(row)
        result = []
        for row in found:
            crop = self._recognizer.alignCrop(bgr, row)
            feature = self._recognizer.feature(crop).reshape(-1).astype(np.float32)
            norm = float(np.linalg.norm(feature))
            if norm > 0:
                result.append((tuple(int(v) for v in row[:4]), feature / norm))
        return result

    def _detect(self, bgr, side):
        height, width = bgr.shape[:2]
        scale = min(1.0, side / max(height, width))
        size = (max(1, round(width * scale)), max(1, round(height * scale)))
        small = cv2.resize(bgr, size, interpolation=cv2.INTER_AREA) if scale < 1 else bgr
        self._detector.setInputSize(size)
        rows = self._detector.detect(small)[1]
        if rows is None:
            return []
        rows = rows.copy()
        rows[:, 0:14:2] *= width / size[0]
        rows[:, 1:14:2] *= height / size[1]
        return list(rows)


def _overlap(a, b):
    w = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])
    h = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
    if w <= 0 or h <= 0:
        return 0.0
    return w * h / min(a[2] * a[3], b[2] * b[3])


def group(features, photos, threshold=SAME_PERSON):
    """
    Gesichter zu Personen gruppieren (Average Linkage). photos[i] ist das Foto
    von Gesicht i: zwei Gesichter auf einem Foto sind nicht dieselbe Person.
    Liefert Listen von Indizes, groesste Gruppe zuerst.
    """
    if not len(features):
        return []
    features = np.asarray(features, dtype=np.float32)
    groups = _assign(features, photos, threshold)
    groups = _merge(features, photos, groups, threshold)
    return sorted(groups, key=lambda g: (-len(g), g[0]))


def _assign(features, photos, threshold):
    """Erster Durchgang: jedes Gesicht in die aehnlichste vorhandene Gruppe."""
    sums = np.zeros_like(features)
    sizes = np.zeros(len(features), dtype=np.float32)
    groups, used = [], []
    for i, feature in enumerate(features):
        k = len(groups)
        best = -1
        if k:
            similarity = sums[:k] @ feature / sizes[:k]
            for j in np.argsort(-similarity)[:5]:
                if similarity[j] < threshold:
                    break
                if photos[i] not in used[j]:
                    best = int(j)
                    break
        if best < 0:
            best = k
            groups.append([])
            used.append(set())
        groups[best].append(i)
        used[best].add(photos[i])
        sums[best] += feature
        sizes[best] += 1
    return groups


def _merge(features, photos, groups, threshold):
    """Zweiter Durchgang: aehnlichste Gruppen verschmelzen, bis keine passt."""
    sums = np.stack([features[g].sum(axis=0) for g in groups])
    sizes = np.array([len(g) for g in groups], dtype=np.float32)
    used = [{photos[i] for i in g} for g in groups]
    groups = [list(g) for g in groups]
    similarity = (sums @ sums.T) / np.outer(sizes, sizes)
    np.fill_diagonal(similarity, -1)
    while True:
        a, b = np.unravel_index(int(similarity.argmax()), similarity.shape)
        if similarity[a, b] < threshold:
            break
        # Ein einzelner Fehlgriff darf zwei grosse Gruppen nicht trennen.
        if len(used[a] & used[b]) > 0.1 * min(len(used[a]), len(used[b])):
            similarity[a, b] = similarity[b, a] = -1
            continue
        groups[a] += groups[b]
        used[a] |= used[b]
        sums[a] += sums[b]
        sizes[a] += sizes[b]
        groups[b] = []
        row = (sums @ sums[a]) / (sizes * sizes[a])
        row[[not g for g in groups]] = -1
        row[a] = row[b] = -1
        similarity[a, :] = similarity[:, a] = row
        similarity[b, :] = similarity[:, b] = -1
    return [sorted(g) for g in groups if g]
