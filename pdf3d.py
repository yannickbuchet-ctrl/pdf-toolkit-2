"""Modèles 3D des PDF : lecture et écriture du format U3D (ECMA-363), import OBJ et STL, export OBJ, et recherche,
extraction, insertion et suppression des annotations 3D d'un document.

Sans Qt : l'interface (affichage, aperçu) est dans main.py.

Ce que l'on trouve dans un PDF 3D :
- une annotation /3D (PDF 1.6) dont l'entrée /3DD est un flux /U3D ou /PRC (ou une référence /3DRef vers lui) ;
- une annotation /RichMedia (Acrobat 9, paquet LaTeX media9) dont les « assets » sont des fichiers .u3d ou .prc.

Le U3D est lu ici : nœuds, transformations, maillages de base (CLOD), shaders et matériaux. Les maillages
progressifs (niveaux de détail ajoutés par blocs 0xFFFFFF3C), les nuages de points, les lignes et les textures ne
sont pas décodés : le modèle est alors affiché sans eux, avec une remarque. Le PRC (format d'Adobe, très différent)
est seulement extrait, pas affiché.
"""

import math
import re
import struct

import pymupdf

# --- Codage arithmétique du U3D (ECMA-363, clause 10 et annexe A) ---------------------------------------------------

CONTEXT8 = 0  # contexte des valeurs non compressées : 256 symboles équiprobables
STATIC_FULL = 0x400  # contextes ≥ STATIC_FULL : statiques, STATIC_FULL + R pour R valeurs équiprobables
MAX_RANGE = STATIC_FULL + 0x3FFF  # au-delà, la valeur « compressée » est écrite telle quelle
ELEPHANT = 0x1FFF  # au-delà de ce total, un histogramme dynamique est divisé par deux
MAX_SYMBOL = 0xFFFF
CTX_SHADING = 1  # identifiant du seul contexte dynamique des maillages de base (cShading)

_REV8 = bytes(int(f"{i:08b}"[::-1], 2) for i in range(256))
_REV15 = None  # inversion des bits d'une valeur de 15 bits, créée au premier décodage


class U3DError(ValueError):
    """Fichier U3D illisible ou abîmé."""


class _Histograms:
    """Histogrammes des contextes dynamiques : effectifs de chaque symbole (0 = échappement, effectif initial 1)."""

    def __init__(self):
        self.counts = {}
        self.totals = {}

    def add(self, context, symbol):
        if symbol >= MAX_SYMBOL:
            return
        counts = self.counts.get(context)
        if counts is None:
            counts = self.counts[context] = [1]
            self.totals[context] = 1
        if len(counts) <= symbol:
            counts.extend([0] * (symbol + 32 - len(counts)))
        if self.totals[context] >= ELEPHANT:
            for i, count in enumerate(counts):
                counts[i] = count >> 1
            counts[0] += 1
            self.totals[context] = sum(counts)
        counts[symbol] += 1
        self.totals[context] += 1


class _Reader:
    """Lecture d'un bloc de données U3D (chaque bloc a son propre état de décodage et ses propres contextes)."""

    def __init__(self, data, compressed=True):
        global _REV15
        if _REV15 is None:
            _REV15 = [int(f"{i:015b}"[::-1], 2) for i in range(1 << 15)]
        self.size = len(data) * 8
        self.data = bytes(data) + bytes(8)
        self.pos = 0  # position de lecture, en bits
        self.low, self.high, self.underflow = 0, 0xFFFF, 0
        self.histograms = _Histograms()
        self.compressed = compressed

    def _bits(self, pos, count):
        """count bits lus à partir de la position pos, le premier en poids faible."""
        i = pos >> 3
        return (int.from_bytes(self.data[i:i + 4], "little") >> (pos & 7)) & ((1 << count) - 1)

    def _symbol(self, context):
        # Fonction la plus appelée du décodage (des millions de fois pour un gros modèle) : une seule lecture en mémoire,
        # et des comptes de bits (bit_length) à la place des boucles de décalage de l'implémentation de référence.
        pos = self.pos
        if pos > self.size + 64:
            raise U3DError("fin des données atteinte")
        underflow = self.underflow
        if underflow <= 40:
            i = pos >> 3
            window = int.from_bytes(self.data[i:i + 8], "little") >> (pos & 7)
            code = ((window & 1) << 15) | _REV15[(window >> (1 + underflow)) & 0x7FFF]
        else:
            code = (self._bits(pos, 1) << 15) | _REV15[self._bits(pos + 1 + underflow, 15)]
        low = self.low
        span = self.high + 1 - low
        if context == CONTEXT8 or context >= STATIC_FULL:
            total = 256 if context == CONTEXT8 else context - STATIC_FULL
            if total <= 0:
                raise U3DError("contexte vide")
            cumulative = (total * (1 + code - low) - 1) // span
            if not 0 <= cumulative < total:
                raise U3DError("données incohérentes")
            symbol, frequency = cumulative + 1, 1
        else:
            counts = self.histograms.counts.get(context)
            if counts is None:
                total, symbol, cumulative, frequency = 1, 0, 0, 1
            else:
                total = self.histograms.totals[context]
                target = (total * (1 + code - low) - 1) // span
                if not 0 <= target < total:
                    raise U3DError("données incohérentes")
                cumulative = 0
                for symbol, frequency in enumerate(counts):
                    if cumulative + frequency > target:
                        break
                    cumulative += frequency
            self.histograms.add(context, symbol)
        high = low - 1 + span * (cumulative + frequency) // total
        low = low + span * cumulative // total
        # Bits de tête communs à low et high : ils sont sortis du codeur (boucle E1/E2 de la référence).
        shift = 16 - (low ^ high).bit_length()
        if shift:
            low = (low << shift) & 0xFFFF
            high = ((high << shift) & 0xFFFF) | ((1 << shift) - 1)
            shift += underflow
            underflow = 0
        # Sous-dépassement (E3) : depuis le bit 14, autant de bits que low vaut 1 et high 0.
        run = 15 - (~(low & ~high) & 0x7FFF).bit_length()
        if run:
            low = ((low << run) & 0x7FFF) | (low & 0x8000)
            high = ((high << run) & 0x7FFF) | ((1 << run) - 1) | (high & 0x8000)
            underflow += run
        self.low, self.high, self.underflow = low, high, underflow
        self.pos = pos + shift
        return symbol

    def _coded_bytes(self, count):
        """count octets lus par le codeur (contexte statique de 256 valeurs), en poids faible d'abord. Même calcul que
        _symbol, en une seule boucle : les indices écrits en clair d'un gros maillage en comptent des millions."""
        data, size, rev15, rev8 = self.data, self.size, _REV15, _REV8
        pos, low, high, underflow = self.pos, self.low, self.high, self.underflow
        value = 0
        for k in range(count):
            if pos > size + 64:
                raise U3DError("fin des données atteinte")
            if underflow <= 40:
                i = pos >> 3
                window = int.from_bytes(data[i:i + 8], "little") >> (pos & 7)
                code = ((window & 1) << 15) | rev15[(window >> (1 + underflow)) & 0x7FFF]
            else:
                code = (self._bits(pos, 1) << 15) | rev15[self._bits(pos + 1 + underflow, 15)]
            span = high + 1 - low
            cumulative = (256 * (1 + code - low) - 1) // span
            if not 0 <= cumulative < 256:
                raise U3DError("données incohérentes")
            high = low - 1 + span * (cumulative + 1) // 256
            low = low + span * cumulative // 256
            shift = 16 - (low ^ high).bit_length()
            if shift:
                low = (low << shift) & 0xFFFF
                high = ((high << shift) & 0xFFFF) | ((1 << shift) - 1)
                shift += underflow
                underflow = 0
            run = 15 - (~(low & ~high) & 0x7FFF).bit_length()
            if run:
                low = ((low << run) & 0x7FFF) | (low & 0x8000)
                high = ((high << run) & 0x7FFF) | ((1 << run) - 1) | (high & 0x8000)
                underflow += run
            pos += shift
            value |= rev8[cumulative] << (8 * k)
        self.pos, self.low, self.high, self.underflow = pos, low, high, underflow
        return value

    def u8(self):
        if self.low == 0 and self.high == 0xFFFF and self.underflow == 0:  # état neutre : 8 bits bruts
            value = self._bits(self.pos, 8)
            if self.pos >= self.size:
                raise U3DError("fin des données atteinte")
            self.pos += 8
            return value
        return self._coded_bytes(1)

    def u16(self):
        if self.low == 0 and self.high == 0xFFFF and self.underflow == 0:
            return self.u8() | (self.u8() << 8)
        return self._coded_bytes(2)

    def _raw(self, size):
        """size octets bruts si le décodeur est dans l'état neutre et aligné sur un octet, sinon None."""
        if self.low == 0 and self.high == 0xFFFF and self.underflow == 0 and not self.pos & 7:
            start = self.pos >> 3
            if start + size > self.size >> 3:
                raise U3DError("fin des données atteinte")
            self.pos += 8 * size
            return self.data[start:start + size]
        return None

    def u32(self):
        raw = self._raw(4)
        if raw is not None:
            return int.from_bytes(raw, "little")
        return self._coded_bytes(4)

    def i16(self):
        value = self.u16()
        return value - 0x10000 if value & 0x8000 else value

    def f32(self):
        raw = self._raw(4)
        if raw is not None:
            return struct.unpack("<f", raw)[0]
        return struct.unpack("<f", struct.pack("<I", self.u32()))[0]

    def floats(self, count):
        """count F32 à la suite (lecture directe dans l'état neutre)."""
        raw = self._raw(4 * count)
        if raw is not None:
            return struct.unpack(f"<{count}f", raw)
        return tuple(self.f32() for _ in range(count))

    def f64(self):
        low = self.u32()
        return struct.unpack("<d", struct.pack("<Q", low | (self.u32() << 32)))[0]

    def string(self):
        size = self.u16()
        return bytes(self.u8() for _ in range(size)).decode("utf-8", "replace")

    def _compressed(self, context, plain):
        if not self.compressed or context == CONTEXT8 or context >= MAX_RANGE:
            return plain()
        symbol = self._symbol(context)
        if symbol:
            return symbol - 1
        value = plain()
        if context < STATIC_FULL:
            self.histograms.add(context, value + 1)
        return value

    def cu32(self, context):
        return self._compressed(context, self.u32)

    def cu16(self, context):
        return self._compressed(context, self.u16)

    def cu8(self, context):
        return self._compressed(context, self.u8)

    def tell(self):
        """Position en octets (valable dans l'état neutre, c'est-à-dire hors des valeurs compressées)."""
        return (self.pos + 7) >> 3


class _Writer:
    """Écriture d'un bloc de données U3D, symétrique de _Reader (ECMA-363, 10.4)."""

    def __init__(self):
        self.buffer = bytearray()
        self.pos = 0
        self.low, self.high, self.underflow = 0, 0xFFFF, 0
        self.histograms = _Histograms()
        self.used_compression = False

    def _bit(self, bit):
        i = self.pos >> 3
        if i >= len(self.buffer):
            self.buffer.extend(bytes(1024))
        if bit:
            self.buffer[i] |= 1 << (self.pos & 7)
        self.pos += 1

    def _symbol(self, context, symbol):
        """Écrit un symbole ; renvoie True si c'est l'échappement qui a été écrit (valeur à écrire ensuite)."""
        if context == CONTEXT8 or context >= STATIC_FULL:
            total = 256 if context == CONTEXT8 else context - STATIC_FULL
            cumulative, frequency = symbol - 1, 1
        else:
            counts = self.histograms.counts.get(context)
            total = self.histograms.totals[context] if counts is not None else 1
            frequency = counts[symbol] if counts is not None and symbol < len(counts) else 0
            if frequency == 0:
                symbol = 0
                frequency = counts[0] if counts is not None else 1
                cumulative = 0
            else:
                cumulative = sum(counts[:symbol])
        span = self.high + 1 - self.low
        self.high = self.low - 1 + span * (cumulative + frequency) // total
        self.low = self.low + span * cumulative // total
        if context != CONTEXT8 and context < STATIC_FULL:
            self.histograms.add(context, symbol)
        bit = self.low >> 15
        while (self.high & 0x8000) == (self.low & 0x8000):
            self.high = ((self.high & 0x7FFF) << 1) | 1
            self._bit(bit)
            while self.underflow:
                self.underflow -= 1
                self._bit(bit ^ 1)
            self.low = (self.low & 0x7FFF) << 1
            bit = self.low >> 15
        while not (self.high & 0x4000) and (self.low & 0x4000):
            self.high = (((self.high & 0x7FFF) << 1) & 0xFFFF) | 0x8001
            self.low = (self.low << 1) & 0x7FFF
            self.underflow += 1
        return symbol == 0

    def _neutral(self):
        return self.low == 0 and self.high == 0xFFFF and self.underflow == 0 and not self.pos & 7

    def raw(self, data):
        """Octets écrits tels quels : équivalent à une suite de u8 quand le codeur est dans l'état neutre."""
        if not self._neutral():
            for byte in data:
                self.u8(byte)
            return
        start = self.pos >> 3
        if len(self.buffer) < start + len(data):
            self.buffer.extend(bytes(start + len(data) - len(self.buffer) + 1024))
        self.buffer[start:start + len(data)] = data
        self.pos += 8 * len(data)

    def u8(self, value):
        if self._neutral():
            self.raw(bytes((value & 0xFF,)))
            return
        self._symbol(CONTEXT8, _REV8[value & 0xFF] + 1)

    def u16(self, value):
        self.u8(value)
        self.u8(value >> 8)

    def u32(self, value):
        self.raw(struct.pack("<I", value & 0xFFFFFFFF))

    def f32(self, value):
        self.raw(struct.pack("<f", value))

    def floats(self, values):
        self.raw(struct.pack(f"<{len(values)}f", *values))

    def string(self, text):
        data = text.encode("utf-8")
        self.u16(len(data))
        for byte in data:
            self.u8(byte)

    def cu32(self, context, value):
        self.used_compression = True
        if context == CONTEXT8 or context >= MAX_RANGE:
            self.u32(value)
        elif self._symbol(context, value + 1):
            self.u32(value)
            if context < STATIC_FULL:
                self.histograms.add(context, value + 1)

    def data(self):
        if not self.used_compression:
            return bytes(self.buffer[:(self.pos + 7) >> 3])
        self.u32(0)  # vide le codeur ; puis 4 octets nuls, comme le kit de référence d'Intel
        return bytes(self.buffer[:(self.pos + 7) >> 3]) + bytes(4)


def _block(block_type, data):
    padding = bytes(-len(data) % 4)
    return struct.pack("<III", block_type, len(data), 0) + data + padding


def _iter_blocks(data, offset=0, end=None):
    end = len(data) if end is None else end
    while offset + 12 <= end:
        block_type, data_size, meta_size = struct.unpack_from("<III", data, offset)
        start = offset + 12
        if start + data_size > end:
            raise U3DError("bloc tronqué")
        yield block_type, data[start:start + data_size]
        offset = start + ((data_size + 3) & ~3) + ((meta_size + 3) & ~3)


# --- Modèle en mémoire ----------------------------------------------------------------------------------------------


class Part:
    """Un maillage triangulaire : sommets (x, y, z), triangles (i, j, k) et couleur de chaque triangle (r, g, b, a)."""

    def __init__(self, name, vertices, triangles, colors):
        self.name = name
        self.vertices = vertices
        self.triangles = triangles
        self.colors = colors


class Model:
    """Modèle 3D décodé : pièces en coordonnées du monde, et remarques sur ce qui n'a pas pu être affiché."""

    def __init__(self, parts, notes=()):
        self.parts = [part for part in parts if part.triangles]
        self.notes = list(notes)

    @property
    def triangle_count(self):
        return sum(len(part.triangles) for part in self.parts)

    def bounds(self):
        lows, highs = [math.inf] * 3, [-math.inf] * 3
        for part in self.parts:
            for vertex in part.vertices:
                for k in range(3):
                    if vertex[k] < lows[k]:
                        lows[k] = vertex[k]
                    if vertex[k] > highs[k]:
                        highs[k] = vertex[k]
        if lows[0] == math.inf:
            return (0.0, 0.0, 0.0), (0.0, 0.0, 0.0)
        return tuple(lows), tuple(highs)


DEFAULT_COLOR = (0.72, 0.72, 0.74, 1.0)
IDENTITY = (1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0)


def _multiply(a, b):
    """Produit de deux matrices 4 × 4 rangées par colonnes (convention U3D)."""
    return tuple(sum(a[k * 4 + r] * b[c * 4 + k] for k in range(4)) for c in range(4) for r in range(4))


def _apply(m, p):
    x, y, z = p
    return (m[0] * x + m[4] * y + m[8] * z + m[12],
            m[1] * x + m[5] * y + m[9] * z + m[13],
            m[2] * x + m[6] * y + m[10] * z + m[14])


# --- Lecture du U3D -------------------------------------------------------------------------------------------------


def is_u3d(data):
    return data[:4] == b"U3D\x00"


def is_prc(data):
    return data[:3] == b"PRC"


def read_u3d(data):
    """Décode un fichier U3D et renvoie un Model (pièces placées dans le monde)."""
    if not is_u3d(data):
        raise U3DError("ce n'est pas un fichier U3D")
    state = {"compressed": True, "nodes": {}, "meshes": {}, "decls": {}, "shading": {}, "shaders": {},
             "materials": {}, "notes": set()}
    _read_blocks(data, 0, len(data), state, top=True)
    return _build_model(state)


def _parents(r):
    parents = []
    for _ in range(r.u32()):
        name = r.string()
        matrix = tuple(r.f32() for _ in range(16))
        parents.append((name, matrix))
    return parents


def _read_blocks(data, offset, end, state, top=False):
    for block_type, block in _iter_blocks(data, offset, end):
        if block_type == 0x00443355 and top:
            r = _Reader(block)
            r.i16(), r.i16()
            state["compressed"] = not (r.u32() & 0x4)
            continue
        r = _Reader(block, state["compressed"])
        try:
            _read_block(block_type, block, r, state)
        except (U3DError, IndexError, struct.error) as exc:
            raise U3DError(f"bloc {block_type:08X} illisible ({exc})") from None


def _read_block(block_type, block, r, state):
    notes = state["notes"]
    if block_type == 0xFFFFFF14:  # chaîne de modificateurs : ses blocs sont à la suite de l'en-tête
        r.string()
        r.u32()
        attributes = r.u32()
        skip = (16 if attributes & 1 else 0) + (24 if attributes & 2 else 0)
        offset = r.tell() + skip
        offset += -offset % 4
        count, = struct.unpack_from("<I", block, offset)
        if count:
            _read_blocks(block, offset + 4, len(block), state)
    elif block_type in (0xFFFFFF21, 0xFFFFFF22):  # nœud groupe ou modèle
        name = r.string()
        node = {"parents": _parents(r), "resource": None, "visible": True}
        if block_type == 0xFFFFFF22:
            node["resource"] = r.string()
            node["visible"] = r.u32() != 0
        state["nodes"][name] = node
    elif block_type in (0xFFFFFF23, 0xFFFFFF24):  # lumière, vue : seule leur place compte (enfants possibles)
        name = r.string()
        state["nodes"].setdefault(name, {"parents": _parents(r), "resource": None, "visible": False})
    elif block_type == 0xFFFFFF31:
        name = r.string()
        r.u32()
        attributes = r.u32()
        counts = [r.u32() for _ in range(6)]  # faces, positions, normales, diffuses, spéculaires, textures
        shadings = []
        for _ in range(r.u32()):
            shading_attributes = r.u32()
            layers = r.u32()
            for _ in range(layers):
                r.u32()
            r.u32()
            shadings.append((shading_attributes, layers))
        # Résolutions minimale et maximale : sans effet ici. Des écrivains mettent 0 et le maximum tout en donnant tout
        # le maillage dans la base : seul un maillage de base incomplet signale des niveaux de détail non décodés.
        r.u32(), r.u32()
        state["decls"][name] = {"normals": not (attributes & 1), "shadings": shadings, "counts": counts}
    elif block_type == 0xFFFFFF3B:
        name = r.string()
        decl = state["decls"].get(name)
        if decl is None:
            return
        r.u32()
        faces, positions, normals, diffuse, specular, texcoords = (r.u32() for _ in range(6))
        if faces < decl["counts"][0]:
            notes.add("progressive")  # le reste des triangles est dans des blocs progressifs, non décodés
        values = r.floats(3 * positions)
        vertices = [values[i:i + 3] for i in range(0, len(values), 3)]
        r.floats(3 * normals)
        values = r.floats(4 * diffuse)
        colors = [values[i:i + 4] for i in range(0, len(values), 4)]
        r.floats(4 * specular + 4 * texcoords)
        triangles, shading_ids, face_colors = [], [], []
        shadings = decl["shadings"] or [(0, 0)]
        for _ in range(faces):
            shading_id = r.cu32(CTX_SHADING)
            attributes, layers = shadings[shading_id] if shading_id < len(shadings) else shadings[0]
            corners, corner_colors = [], []
            for _ in range(3):
                corners.append(r.cu32(STATIC_FULL + positions))
                if decl["normals"]:
                    r.cu32(STATIC_FULL + normals)
                if attributes & 1:
                    corner_colors.append(r.cu32(STATIC_FULL + diffuse))
                if attributes & 2:
                    r.cu32(STATIC_FULL + specular)
                for _ in range(layers):
                    r.cu32(STATIC_FULL + texcoords)
            if max(corners) >= positions:
                raise U3DError("indice de sommet invalide")
            triangles.append(tuple(corners))
            shading_ids.append(shading_id)
            if corner_colors and all(i < len(colors) for i in corner_colors):
                face_colors.append(tuple(sum(colors[i][k] for i in corner_colors) / 3 for k in range(4)))
            else:
                face_colors.append(None)
        state["meshes"][name] = {"vertices": vertices, "triangles": triangles, "shading_ids": shading_ids,
                                 "colors": face_colors}
    elif block_type == 0xFFFFFF3C:
        notes.add("progressive")
    elif block_type in (0xFFFFFF36, 0xFFFFFF37, 0xFFFFFF3E, 0xFFFFFF3F):
        notes.add("lines")
    elif block_type == 0xFFFFFF45:
        name = r.string()
        r.u32()
        r.u32()
        lists = []
        for _ in range(r.u32()):
            lists.append([r.string() for _ in range(r.u32())])
        state["shading"].setdefault(name, lists)  # le premier trouvé (chaîne du nœud avant celle de la ressource)
    elif block_type == 0xFFFFFF53:
        name = r.string()
        r.u32()
        r.f32()
        for _ in range(5):
            r.u32()
        state["shaders"][name] = r.string()
    elif block_type == 0xFFFFFF54:
        name = r.string()
        r.u32()
        values = [r.f32() for _ in range(14)]
        diffuse, emissive, opacity = values[3:6], values[9:12], values[13]
        # Couleur affichée : la diffuse, éclaircie par l'émissive (matériaux « lumineux » sans diffuse).
        color = tuple(min(1.0, max(0.0, d + e)) for d, e in zip(diffuse, emissive))
        state["materials"][name] = color + (min(1.0, max(0.05, opacity)),)
    elif block_type in (0xFFFFFF55, 0xFFFFFF5C):
        notes.add("textures")


def _world_matrices(name, nodes, stack=()):
    """Matrices du nœud name dans le monde, une par chemin jusqu'à la racine (nœud sans nom)."""
    if name == "" or name not in nodes:
        return [IDENTITY]
    if name in stack or len(stack) > 64:
        return []
    node = nodes[name]
    if not node["parents"]:
        return [IDENTITY]
    result = []
    for parent, local in node["parents"]:
        for matrix in _world_matrices(parent, nodes, stack + (name,)):
            result.append(_multiply(matrix, local))
            if len(result) >= 256:
                return result
    return result


def _build_model(state):
    nodes, meshes = state["nodes"], state["meshes"]
    parts = []
    used = set()
    for name, node in nodes.items():
        mesh = meshes.get(node["resource"]) if node["resource"] is not None else None
        if mesh is None or not node["visible"]:
            continue
        used.add(node["resource"])
        lists = state["shading"].get(name) or state["shading"].get(node["resource"]) or []
        palette = {}
        for shading_id in set(mesh["shading_ids"]):
            shader_list = lists[shading_id] if shading_id < len(lists) else (lists[0] if lists else [])
            material = state["shaders"].get(shader_list[0]) if shader_list else None
            palette[shading_id] = state["materials"].get(material, DEFAULT_COLOR)
        colors = [own if own is not None else palette[shading_id]
                  for own, shading_id in zip(mesh["colors"], mesh["shading_ids"])]
        for matrix in _world_matrices(name, nodes):
            parts.append(Part(name, [_apply(matrix, p) for p in mesh["vertices"]], mesh["triangles"], colors))
    if not parts:  # maillages sans nœud (fichier incomplet) : affichés tels quels
        for name, mesh in meshes.items():
            if name not in used:
                colors = [own or DEFAULT_COLOR for own in mesh["colors"]]
                parts.append(Part(name, mesh["vertices"], mesh["triangles"], colors))
    notes = []
    if "progressive" in state["notes"]:
        notes.append("Ce modèle est enregistré en plusieurs niveaux de détail : seule sa version de base est "
                     "affichée, plus simple que l'original.")
    if "textures" in state["notes"]:
        notes.append("Les textures (images plaquées sur le modèle) ne sont pas affichées.")
    if "lines" in state["notes"]:
        notes.append("Les lignes et les nuages de points du modèle ne sont pas affichés.")
    return Model(parts, notes)


# --- Écriture du U3D ------------------------------------------------------------------------------------------------


def _ascii_name(name, used):
    base = re.sub(r"[^0-9A-Za-z_-]+", "_", name).strip("_") or "objet"
    candidate, index = base, 0
    while candidate in used:
        index += 1
        candidate = f"{base}_{index}"
    used.add(candidate)
    return candidate


def write_u3d(model):
    """Encode un Model en fichier U3D (maillages de base, un matériau par couleur, sans perte de précision)."""
    declarations, continuations = [], []
    used_names = set()
    materials = {}  # couleur → nom du shader
    shader_blocks = []
    for part in model.parts:
        if not part.triangles:
            continue
        name = _ascii_name(part.name, used_names)
        mesh_name = f"{name}_maillage"
        # Une liste de shaders par couleur utilisée dans la pièce.
        part_colors = []
        shading_of = {}
        for color in part.colors:
            color = tuple(round(c, 4) for c in (tuple(color) + (1.0,))[:4])
            if color not in shading_of:
                shading_of[color] = len(part_colors)
                part_colors.append(color)
        for color in part_colors:
            if color not in materials:
                shader = f"couleur{len(materials) + 1}"
                materials[color] = shader
                shader_blocks.append(_block(0xFFFFFF53, _plain(lambda w, s=shader: (
                    w.string(s), w.u32(1), w.f32(0.0), w.u32(0x617), w.u32(0x606), w.u32(1), w.u32(0), w.u32(0),
                    w.string(s)))))
                r, g, b, a = color
                shader_blocks.append(_block(0xFFFFFF54, _plain(lambda w, s=shader, r=r, g=g, b=b, a=a: (
                    w.string(s), w.u32(0x3F),
                    w.f32(r * 0.3), w.f32(g * 0.3), w.f32(b * 0.3),
                    w.f32(r), w.f32(g), w.f32(b),
                    w.f32(0.15), w.f32(0.15), w.f32(0.15),
                    w.f32(0.0), w.f32(0.0), w.f32(0.0),
                    w.f32(0.1), w.f32(a)))))

        node = _block(0xFFFFFF22, _plain(lambda w: (
            w.string(name), w.u32(1), w.string(""), [w.f32(v) for v in IDENTITY], w.string(mesh_name), w.u32(3))))
        shading = _block(0xFFFFFF45, _plain(lambda w: (
            w.string(name), w.u32(1), w.u32(1), w.u32(len(part_colors)),
            [(w.u32(1), w.string(materials[c])) for c in part_colors])))
        declarations.append(_chain(name, 0, [node, shading]))

        vertices, triangles = part.vertices, part.triangles
        normals = []
        for i, j, k in triangles:
            a, b, c = vertices[i], vertices[j], vertices[k]
            ux, uy, uz = b[0] - a[0], b[1] - a[1], b[2] - a[2]
            vx, vy, vz = c[0] - a[0], c[1] - a[1], c[2] - a[2]
            nx, ny, nz = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
            length = math.sqrt(nx * nx + ny * ny + nz * nz)
            normals.append((nx / length, ny / length, nz / length) if length > 0 else (0.0, 0.0, 1.0))
        face_count, position_count, normal_count = len(triangles), len(vertices), len(normals)
        decl = _plain(lambda w: (
            w.string(mesh_name), w.u32(0),
            w.u32(0), w.u32(face_count), w.u32(position_count), w.u32(normal_count), w.u32(0), w.u32(0), w.u32(0),
            w.u32(len(part_colors)), [(w.u32(0), w.u32(0), w.u32(i)) for i in range(len(part_colors))],
            w.u32(position_count), w.u32(position_count),
            w.u32(1000), w.u32(1000), w.u32(1000),
            [w.f32(1.0) for _ in range(5)],
            # Normales des triangles ; celles qui font moins de 45° à un même sommet sont fusionnées (lissage).
            w.f32(0.7), w.f32(0.5), w.f32(0.985),
            w.u32(0)))
        declarations.append(_chain(mesh_name, 1, [_block(0xFFFFFF31, decl)]))

        w = _Writer()
        w.string(mesh_name)
        w.u32(0)
        for count in (face_count, position_count, normal_count, 0, 0, 0):
            w.u32(count)
        w.floats([value for vertex in vertices for value in vertex])
        w.floats([value for normal in normals for value in normal])
        for face, (triangle, color) in enumerate(zip(triangles, part.colors)):
            color = tuple(round(c, 4) for c in (tuple(color) + (1.0,))[:4])
            w.cu32(CTX_SHADING, shading_of[color])
            for corner in triangle:
                w.cu32(STATIC_FULL + position_count, corner)
                w.cu32(STATIC_FULL + normal_count, face)
        continuations.append(_block(0xFFFFFF3B, w.data()))

    body = b"".join(declarations) + b"".join(shader_blocks)
    tail = b"".join(continuations)
    header_size = 12 + 24
    declaration_size = header_size + len(body)
    file_size = declaration_size + len(tail)
    header = _block(0x00443355, struct.pack("<hhIIQI", 0, 0, 0, declaration_size, file_size, 106))
    return header + body + tail


def _plain(fill):
    w = _Writer()
    fill(w)
    return w.data()


def _chain(name, chain_type, blocks):
    w = _Writer()
    w.string(name)
    w.u32(chain_type)
    w.u32(0)
    head = w.data()
    head += bytes(-len(head) % 4)
    return _block(0xFFFFFF14, head + struct.pack("<I", len(blocks)) + b"".join(blocks))


# --- OBJ et STL -----------------------------------------------------------------------------------------------------


def read_obj(text, mtl_text=None, y_up=True):
    """Lit un fichier OBJ (polygones triangulés, groupes, couleurs Kd du fichier MTL s'il est fourni).

    Les OBJ ont presque toujours l'axe Y vers le haut ; les visionneuses de PDF 3D, l'axe Z : y_up redresse le
    modèle.
    """
    kd = {}
    current = None
    for line in (mtl_text or "").splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[0] == "newmtl":
            current = " ".join(fields[1:])
        elif len(fields) >= 4 and fields[0] == "Kd" and current is not None:
            try:
                kd[current] = tuple(min(1.0, max(0.0, float(v))) for v in fields[1:4]) + (1.0,)
            except ValueError:
                pass
        elif len(fields) >= 2 and fields[0] in ("d", "Tr") and current in kd:
            try:
                alpha = float(fields[1])
                kd[current] = kd[current][:3] + ((alpha if fields[0] == "d" else 1.0 - alpha),)
            except ValueError:
                pass
    vertices = []
    groups = {}  # nom → [triangles en indices globaux, couleurs]
    order = []
    group, color = "objet", DEFAULT_COLOR
    for line in text.splitlines():
        fields = line.split()
        if not fields:
            continue
        keyword = fields[0]
        if keyword == "v" and len(fields) >= 4:
            x, y, z = (float(v) for v in fields[1:4])
            vertices.append((x, -z, y) if y_up else (x, y, z))
        elif keyword in ("o", "g") and len(fields) >= 2:
            group = " ".join(fields[1:])
        elif keyword == "usemtl":
            color = kd.get(" ".join(fields[1:]), DEFAULT_COLOR)
        elif keyword == "f" and len(fields) >= 4:
            indices = []
            for field in fields[1:]:
                index = int(field.split("/")[0])
                indices.append(index - 1 if index > 0 else len(vertices) + index)
            if group not in groups:
                groups[group] = ([], [])
                order.append(group)
            triangles, colors = groups[group]
            for k in range(1, len(indices) - 1):
                triangles.append((indices[0], indices[k], indices[k + 1]))
                colors.append(color)
    parts = []
    for name in order:
        triangles, colors = groups[name]
        triangles = [t for t in triangles if all(0 <= i < len(vertices) for i in t)]
        parts.append(_compact(name, vertices, triangles, colors[:len(triangles)]))
    return Model(parts)


def _compact(name, vertices, triangles, colors):
    """Pièce ne gardant que les sommets utilisés par ses triangles."""
    remap = {}
    own = []
    result = []
    for triangle in triangles:
        corners = []
        for i in triangle:
            if i not in remap:
                remap[i] = len(own)
                own.append(vertices[i])
            corners.append(remap[i])
        result.append(tuple(corners))
    return Part(name, own, result, list(colors))


def read_stl(data):
    """Lit un fichier STL binaire ou texte ; les sommets identiques sont fusionnés."""
    triangles_xyz = []
    count = struct.unpack_from("<I", data, 80)[0] if len(data) >= 84 else -1
    if count >= 0 and len(data) == 84 + 50 * count:
        for i in range(count):
            values = struct.unpack_from("<12f", data, 84 + 50 * i)
            triangles_xyz.append((values[3:6], values[6:9], values[9:12]))
    else:
        text = data.decode("latin-1")
        points = [tuple(float(v) for v in m) for m in re.findall(r"vertex\s+(\S+)\s+(\S+)\s+(\S+)", text)]
        triangles_xyz = [tuple(points[i:i + 3]) for i in range(0, len(points) - 2, 3)]
    index = {}
    vertices, triangles = [], []
    for triangle in triangles_xyz:
        corners = []
        for point in triangle:
            key = tuple(round(c, 6) for c in point)
            if key not in index:
                index[key] = len(vertices)
                vertices.append(tuple(point))
            corners.append(index[key])
        if len(set(corners)) == 3:
            triangles.append(tuple(corners))
    return Model([Part("objet", vertices, triangles, [DEFAULT_COLOR] * len(triangles))])


def write_obj(model, mtl_name):
    """Texte OBJ et MTL du modèle (coordonnées du monde, axe Z vers le haut comme dans le PDF)."""
    obj = [f"# Exporté par PDF Toolkit 2", f"mtllib {mtl_name}"]
    mtl = ["# Couleurs du modèle"]
    names = {}
    offset = 1
    for part in model.parts:
        obj.append(f"o {re.sub(r'\s+', '_', part.name) or 'objet'}")
        for x, y, z in part.vertices:
            obj.append(f"v {x:.6g} {y:.6g} {z:.6g}")
        current = None
        for (i, j, k), color in zip(part.triangles, part.colors):
            color = tuple(round(c, 4) for c in (tuple(color) + (1.0,))[:4])
            if color not in names:
                names[color] = f"couleur{len(names) + 1}"
                r, g, b, a = color
                mtl += [f"newmtl {names[color]}", f"Kd {r:.4f} {g:.4f} {b:.4f}", f"d {a:.4f}", ""]
            if color != current:
                obj.append(f"usemtl {names[color]}")
                current = color
            obj.append(f"f {i + offset} {j + offset} {k + offset}")
        offset += len(part.vertices)
    return "\n".join(obj) + "\n", "\n".join(mtl) + "\n"


# --- Caméra ---------------------------------------------------------------------------------------------------------


def camera_for(model, direction=(-0.55, -1.0, 0.6), fov=30.0):
    """Vue par défaut d'un modèle : matrice C2W du PDF (12 nombres) et distance au centre de rotation.

    Construction identique à celle du paquet LaTeX media9 : axes de la caméra = gauche, haut, visée.
    direction va du centre du modèle vers la caméra ; l'axe Z du monde est vers le haut.
    """
    low, high = model.bounds()
    center = tuple((a + b) / 2 for a, b in zip(low, high))
    radius = max(1e-6, math.dist(low, high) / 2)
    distance = radius / math.sin(math.radians(fov / 2)) * 1.05
    return c2w_matrix(center, direction, distance), distance


def c2w_matrix(center, direction, distance):
    length = math.sqrt(sum(c * c for c in direction)) or 1.0
    view = tuple(-c / length for c in direction)
    if abs(view[0]) + abs(view[1]) < 1e-9:
        up = (0.0, 1.0, 0.0) if view[2] < 0 else (0.0, -1.0, 0.0)
        left = (-1.0, 0.0, 0.0)
    else:
        up = (-view[2] * view[0], -view[2] * view[1], 1.0 - view[2] * view[2])
        n = math.sqrt(sum(c * c for c in up))
        up = tuple(c / n for c in up)
        left = (view[2] * up[1] - view[1] * up[2], view[0] * up[2] - view[2] * up[0],
                view[1] * up[0] - view[0] * up[1])
        n = math.sqrt(sum(c * c for c in left))
        left = tuple(c / n for c in left)
    position = tuple(c - distance * v for c, v in zip(center, view))
    return list(left) + list(up) + list(view) + list(position)


# --- PDF ------------------------------------------------------------------------------------------------------------


def _refs(text):
    return [int(n) for n in re.findall(r"(\d+)\s+\d+\s+R", text or "")]


def _pdf_string(token):
    """Valeur d'une chaîne PDF « (…) » ou « <…> » telle que la renvoie PyMuPDF."""
    if token.startswith("<"):
        try:
            data = bytes.fromhex(re.sub(r"\s", "", token[1:-1]))
        except ValueError:
            return ""
    else:
        body = token[1:-1]
        out = bytearray()
        i = 0
        escapes = {"n": 10, "r": 13, "t": 9, "b": 8, "f": 12}
        while i < len(body):
            c = body[i]
            if c == "\\" and i + 1 < len(body):
                i += 1
                c = body[i]
                if c in escapes:
                    out.append(escapes[c])
                elif c.isdigit():
                    digits = re.match(r"[0-7]{1,3}", body[i:]).group()
                    out.append(int(digits, 8) & 0xFF)
                    i += len(digits) - 1
                elif c not in "\r\n":
                    out.extend(c.encode("latin-1", "replace"))
            else:
                out.extend(c.encode("latin-1", "replace") if ord(c) < 256 else c.encode("utf-8"))
            i += 1
        data = bytes(out)
    if data[:2] == b"\xfe\xff":
        return data[2:].decode("utf-16-be", "replace")
    if data[:3] == b"\xef\xbb\xbf":
        return data[3:].decode("utf-8", "replace")
    return data.decode("latin-1")


def _name_tree_pairs(doc, kind, value, depth=0):
    """Couples (nom, xref) d'un tableau /Names ou d'un arbre de noms (/Kids)."""
    pairs = []
    if kind == "array":
        tokens = re.findall(r"\((?:\\.|[^\\)])*\)|<[0-9A-Fa-f\s]*>|\d+\s+\d+\s+R", value)
        name = None
        for token in tokens:
            if token[0] in "(<":
                name = _pdf_string(token)
            elif name is not None:
                pairs.append((name, _refs(token)[0]))
                name = None
    return pairs


def _annotation_xrefs(doc, page):
    kind, value = doc.xref_get_key(page.xref, "Annots")
    if kind == "xref":
        kind, value = "array", doc.xref_object(_refs(value)[0], compressed=True)
    return _refs(value) if kind == "array" else []


def _key(doc, xref, path):
    try:
        return doc.xref_get_key(xref, path)
    except Exception:
        return "null", "null"


def _stream(doc, xref):
    try:
        return doc.xref_stream(xref) or b""
    except Exception:
        return b""


def find_models(doc):
    """Modèles 3D du document : liste de dict (page, rect en coordonnées MuPDF de la page non pivotée, annot,
    stream, format « U3D » ou « PRC », name, size, kind « 3D » ou « RichMedia »)."""
    models = []
    if not doc.is_pdf:
        return models
    for page in doc:
        for annot in _annotation_xrefs(doc, page):
            subtype = _key(doc, annot, "Subtype")[1]
            found = []
            if subtype == "/3D":
                kind, value = _key(doc, annot, "3DD")
                if kind == "xref":
                    stream = _refs(value)[0]
                    if _key(doc, stream, "Type")[1] == "/3DRef":
                        kind, value = _key(doc, stream, "3DD")
                        stream = _refs(value)[0] if kind == "xref" else None
                    if stream is not None:
                        found.append((stream, _pdf_string_or(_key(doc, annot, "Contents"))))
            elif subtype == "/RichMedia":
                kind, value = _key(doc, annot, "RichMediaContent/Assets/Names")
                if kind == "xref":
                    kind, value = "array", doc.xref_object(_refs(value)[0], compressed=True)
                for name, filespec in _name_tree_pairs(doc, kind, value):
                    kind, ref = _key(doc, filespec, "EF/F")
                    if kind == "xref":
                        found.append((_refs(ref)[0], name))
            for stream, name in found:
                data = _stream(doc, stream)
                fmt = "U3D" if is_u3d(data) else "PRC" if is_prc(data) else None
                if fmt is None:
                    continue
                rect_text = _key(doc, annot, "Rect")[1]
                try:
                    x0, y0, x1, y1 = (float(v) for v in rect_text.strip("[]").split()[:4])
                except ValueError:
                    continue
                rect = (pymupdf.Rect(x0, y0, x1, y1) * page.transformation_matrix).normalize()
                models.append({"page": page.number, "rect": tuple(rect), "annot": annot, "stream": stream,
                               "format": fmt, "name": name or f"modèle {len(models) + 1}", "size": len(data),
                               "kind": subtype[1:]})
    return models


def _pdf_string_or(key):
    """Texte d'une entrée chaîne (PyMuPDF la renvoie déjà décodée)."""
    kind, value = key
    return value if kind == "string" else ""


def model_data(doc, model):
    return _stream(doc, model["stream"])


def _view_text(doc, kind, value):
    if kind == "xref":
        return doc.xref_object(_refs(value)[0], compressed=True)
    return value if kind == "dict" else None


def _view_from_text(doc, text, index=0):
    """C2W et distance de la vue numéro index d'un dictionnaire de vue ou d'un tableau de vues."""
    if text is None:
        return None
    if text.lstrip().startswith("["):
        items = re.findall(r"<<(?:[^<>]|<<(?:[^<>]|<<[^<>]*>>|<[^<>]*>)*>>|<[^<>]*>)*>>|\d+\s+\d+\s+R", text)
        if not items:
            return None
        item = items[min(max(index, 0), len(items) - 1)]
        text = doc.xref_object(_refs(item)[0], compressed=True) if item.endswith("R") else item
    match = re.search(r"/C2W\s*\[([^\]]*)\]", text)
    if not match or re.search(r"/MS\s*/U3D", text):
        return None
    try:
        c2w = [float(v) for v in match.group(1).split()]
    except ValueError:
        return None
    if len(c2w) != 12:
        return None
    distance = re.search(r"/CO\s+([-+0-9.eE]+)", text)
    ortho = re.search(r"/Subtype\s*/O\b", text)
    fov = re.search(r"/FOV\s+([-+0-9.eE]+)", text)
    return {"c2w": c2w, "distance": float(distance.group(1)) if distance else None,
            "fov": None if ortho else (float(fov.group(1)) if fov else 30.0)}


def default_view(doc, model):
    """Vue par défaut choisie par l'auteur du PDF (caméra), ou None si elle n'est pas lisible."""
    annot = model["annot"]
    try:
        if model["kind"] == "3D":
            kind, value = _key(doc, annot, "3DV")
            if kind in ("xref", "dict"):
                return _view_from_text(doc, _view_text(doc, kind, value))
            stream = model["stream"]
            views = _view_text(doc, *_key(doc, stream, "VA"))
            if views is None:
                views = _key(doc, stream, "VA")[1] if _key(doc, stream, "VA")[0] == "array" else None
            index = 0
            if kind == "int":
                index = int(value)
            elif value == "/L" and views:
                index = 10 ** 6
            elif kind in ("null", "name") and value != "/F":
                dv_kind, dv = _key(doc, stream, "DV")
                if dv_kind in ("xref", "dict"):
                    return _view_from_text(doc, _view_text(doc, dv_kind, dv))
                if dv_kind == "int":
                    index = int(dv)
            return _view_from_text(doc, views, index)
        kind, value = _key(doc, annot, "RichMediaSettings/Activation/View")
        if kind in ("xref", "dict"):
            return _view_from_text(doc, _view_text(doc, kind, value))
        kind, value = _key(doc, annot, "RichMediaContent/Views")
        if kind == "xref":
            kind, value = "array", doc.xref_object(_refs(value)[0], compressed=True)
        return _view_from_text(doc, value if kind == "array" else None)
    except Exception:
        return None


def _pdf_text(text):
    """Chaîne PDF littérale (UTF-16 si elle a des caractères hors ASCII)."""
    if all(32 <= ord(c) < 127 for c in text):
        return "(" + text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") + ")"
    return "<FEFF" + text.encode("utf-16-be").hex().upper() + ">"


def insert_model(doc, page, rect, data, fmt, poster, view=None, name="Modèle 3D"):
    """Ajoute une annotation 3D (PDF 1.6) à la page.

    rect : emplacement en coordonnées MuPDF de la page non pivotée. data : fichier U3D ou PRC. poster : (largeur,
    hauteur, octets RVB) de l'image affichée tant que le modèle n'est pas activé (et par les lecteurs sans 3D).
    view : {"c2w", "distance"} de la vue par défaut, ou None (le lecteur cadre alors le modèle lui-même).
    Renvoie le xref de l'annotation.
    """
    pdf_rect = (pymupdf.Rect(rect) * ~page.transformation_matrix).normalize()
    numbers = " ".join(f"{v:.6g}" for v in pdf_rect)

    width, height, rgb = poster
    image = doc.get_new_xref()
    doc.update_object(image, f"<< /Type /XObject /Subtype /Image /Width {width} /Height {height} "
                             "/ColorSpace /DeviceRGB /BitsPerComponent 8 >>")
    doc.update_stream(image, rgb)
    form = doc.get_new_xref()
    w, h = pdf_rect.width, pdf_rect.height
    doc.update_object(form, f"<< /Type /XObject /Subtype /Form /BBox [0 0 {w:.6g} {h:.6g}] "
                            f"/Resources << /XObject << /Im0 {image} 0 R >> >> >>")
    doc.update_stream(form, f"q {w:.6g} 0 0 {h:.6g} 0 0 cm /Im0 Do Q".encode())

    views = ""
    if view is not None:
        c2w = " ".join(f"{v:.9g}" for v in view["c2w"])
        views = (f"/VA [ << /Type /3DView /XN {_pdf_text('Vue par défaut')} /IN {_pdf_text('Vue par défaut')} "
                 f"/MS /M /C2W [{c2w}] /CO {view['distance']:.9g} "
                 "/P << /Subtype /P /FOV 30 /PS /Min >> /LS << /Type /3DLightingScheme /Subtype /CAD >> "
                 "/BG << /Type /3DBG /Subtype /SC /CS /DeviceRGB /C [1 1 1] >> >> ] /DV 0")
    stream = doc.get_new_xref()
    doc.update_object(stream, f"<< /Type /3D /Subtype /{fmt} {views} >>")
    doc.update_stream(stream, data)

    annot = doc.get_new_xref()
    doc.update_object(annot, f"<< /Type /Annot /Subtype /3D /Rect [{numbers}] /F 4 /Contents {_pdf_text(name)} "
                             f"/P {page.xref} 0 R /3DD {stream} 0 R {'/3DV /D' if view is not None else ''} "
                             "/3DA << /A /PO /D /PC >> "
                             f"/AP << /N {form} 0 R >> /BS << /W 0 >> >>")
    kind, value = doc.xref_get_key(page.xref, "Annots")
    if kind == "xref":
        target = _refs(value)[0]
        doc.update_object(target, "[" + " ".join(f"{x} 0 R" for x in _refs(doc.xref_object(target)) + [annot]) + "]")
    else:
        existing = _refs(value) if kind == "array" else []
        doc.xref_set_key(page.xref, "Annots", "[" + " ".join(f"{x} 0 R" for x in existing + [annot]) + "]")
    # Les annotations 3D sont du PDF 1.6 : la version du catalogue l'emporte sur celle de l'en-tête.
    version = re.search(r"(\d+)\.(\d+)", doc.metadata.get("format", "") or "")
    if version and (int(version.group(1)), int(version.group(2))) < (1, 6):
        doc.xref_set_key(doc.pdf_catalog(), "Version", "/1.7")
    return annot


def remove_model(doc, model):
    """Retire l'annotation du modèle de sa page (les objets devenus inutiles partent à l'enregistrement)."""
    page = doc[model["page"]]
    annot = model["annot"]
    kind, value = doc.xref_get_key(page.xref, "Annots")
    if kind == "xref":
        target = _refs(value)[0]
        remaining = [x for x in _refs(doc.xref_object(target)) if x != annot]
        doc.update_object(target, "[" + " ".join(f"{x} 0 R" for x in remaining) + "]")
    elif kind == "array":
        remaining = [x for x in _refs(value) if x != annot]
        doc.xref_set_key(page.xref, "Annots", "[" + " ".join(f"{x} 0 R" for x in remaining) + "]")
