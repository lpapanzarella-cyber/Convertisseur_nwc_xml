#!/usr/bin/env python3
"""
nwctxt -> MusicXML converter.

Reads either a binary [NWZ]/[NWC] file (decompresses zlib payload) or
the textual nwctxt format produced by NoteWorthy Composer's "Save As text".

Outputs a MusicXML 3.1 partwise file that MuseScore can open directly.

Handled features:
  * Multi-staff scores with per-staff clef/key/time
  * Treble (incl. octave shifts), Bass, Alto, Tenor clefs
  * Notes, rests, chords, triplets (with proper <tuplet> brackets), ties, slurs
  * Dotted / double-dotted durations
  * Accidentals (#, b, n, x, v) with measure-scoped tracking
  * Dynamics (pp, p, mp, mf, f, ff, fff, sfz, etc.)
  * Crescendo / Diminuendo hairpins (detected from per-note Opts)
  * Tempo markings, fermatas, ritardando/accelerando text
  * Lyrics (Lyric1..Lyric8) with syllabic markers and melisma underscores
  * Beam grouping hints
  * Bar styles (section close, double bar, repeats)
"""
import sys
import os
import re
import zlib
from xml.etree.ElementTree import Element, SubElement, tostring
from xml.dom import minidom


# ---------------------------------------------------------------------------
# Read input
# ---------------------------------------------------------------------------
def load_nwctxt(path):
    with open(path, 'rb') as f:
        data = f.read()
    if data.lstrip().startswith(b'!NoteWorthyComposer'):
        return data.decode('utf-8', errors='replace')
    if data[:5] in (b'[NWZ]', b'[NWC]'):
        try:
            raw = zlib.decompress(data[6:])
        except zlib.error:
            for off in (5, 6, 7, 8):
                try:
                    raw = zlib.decompress(data[off:])
                    break
                except zlib.error:
                    continue
            else:
                raise
        i = raw.find(b'!NoteWorthyComposer(')
        j = raw.find(b'!NoteWorthyComposer-End')
        if i < 0 or j < 0:
            raise ValueError("Could not find nwctxt section in decompressed data")
        return raw[i:j + len(b'!NoteWorthyComposer-End')].decode('utf-8', errors='replace')
    text = data.decode('utf-8', errors='replace')
    if '!NoteWorthyComposer' in text:
        return text
    raise ValueError("Unrecognized file format")


# ---------------------------------------------------------------------------
# Parse nwctxt
# ---------------------------------------------------------------------------
def parse_directive(line):
    parts = line.split('|')
    name = parts[1] if len(parts) > 1 else ''
    fields = {}
    for p in parts[2:]:
        if ':' in p:
            k, v = p.split(':', 1)
            if len(v) >= 2 and v.startswith('"') and v.endswith('"'):
                v = v[1:-1]
            fields[k] = v
        else:
            fields[p] = True
    return name, fields


def parse_nwctxt(text):
    staves = []
    current = None
    header = {}
    for line in text.splitlines():
        if not line.startswith('|'):
            continue
        name, fields = parse_directive(line)
        if name == 'AddStaff':
            current = {
                'label': fields.get('Label', fields.get('Name', '')),
                'name': fields.get('Name', ''),
                'group': fields.get('Group', ''),
                'instrument': '',
                'midi_channel': 1,
                'midi_program': 0,
                'lyrics': {},
                'items': [],
            }
            staves.append(current)
        elif name == 'StaffInstrument' and current is not None:
            current['instrument'] = fields.get('Name', '')
            try:
                current['midi_program'] = int(fields.get('Patch', '0'))
            except ValueError:
                pass
        elif name == 'StaffProperties' and current is not None:
            try:
                current['midi_channel'] = int(fields.get('Channel', '1'))
            except ValueError:
                pass
        elif name.startswith('Lyric') and name != 'Lyrics' and current is not None:
            try:
                verse = int(name[5:])
            except ValueError:
                continue
            current['lyrics'][verse] = fields.get('Text', '')
        elif name in ('SongInfo',):
            header.update(fields)
        elif current is not None and name in (
            'Clef', 'Key', 'TimeSig', 'Tempo', 'Dynamic', 'DynamicVariance',
            'TempoVariance', 'Note', 'Rest', 'Chord', 'RestChord',
            'Bar', 'Ending', 'Flow', 'User'
        ):
            current['items'].append((name, fields))
    return header, staves


# ---------------------------------------------------------------------------
# Pitch / clef / key helpers
# ---------------------------------------------------------------------------
LETTERS = ['C', 'D', 'E', 'F', 'G', 'A', 'B']
LETTER_TO_IDX = {l: i for i, l in enumerate(LETTERS)}

CLEF_DEF = {
    'Treble':     ('B', 4, 'G', 2),
    'Bass':       ('D', 3, 'F', 4),
    'Alto':       ('C', 4, 'C', 3),
    'Tenor':      ('A', 3, 'C', 4),
    'Percussion': ('B', 4, 'percussion', 2),
}

OCTAVE_SHIFT = {
    'Octave Up':   1,
    'Octave Down': -1,
    '': 0,
}

ACC_TO_ALTER = {'#': 1, 'b': -1, 'n': 0, 'x': 2, 'v': -2}


def parse_position(pos_str):
    s = pos_str
    tied = s.endswith('^')
    if tied:
        s = s[:-1]
    acc = ''
    if s and s[0] in '#bnxv':
        acc = s[0]
        s = s[1:]
    try:
        step = int(s)
    except ValueError:
        step = 0
    return acc, step, tied


def steps_to_pitch(step, clef_letter, clef_octave, octave_shift=0):
    base_idx = LETTER_TO_IDX[clef_letter]
    idx = base_idx + step
    octave_offset = idx // 7
    letter_idx = idx % 7
    letter = LETTERS[letter_idx]
    octave = clef_octave + octave_offset + octave_shift
    return letter, octave


SHARP_ORDER = ['F', 'C', 'G', 'D', 'A', 'E', 'B']
FLAT_ORDER = ['B', 'E', 'A', 'D', 'G', 'C', 'F']


def parse_key_signature(sig):
    if not sig:
        return 0, {}
    m = re.match(r'^(\d)([b#])$', sig)
    if m:
        n = int(m.group(1))
        if m.group(2) == '#':
            return n, {SHARP_ORDER[i]: 1 for i in range(n)}
        return -n, {FLAT_ORDER[i]: -1 for i in range(n)}
    sharps = sig.count('#')
    flats = sig.count('b')
    if sharps and not flats:
        return sharps, {SHARP_ORDER[i]: 1 for i in range(sharps)}
    if flats and not sharps:
        return -flats, {FLAT_ORDER[i]: -1 for i in range(flats)}
    return 0, {}


# ---------------------------------------------------------------------------
# Durations
# ---------------------------------------------------------------------------
DIVISIONS = 480
DUR_BASE = {
    'Whole': 4 * DIVISIONS,
    'Half': 2 * DIVISIONS,
    '4th': DIVISIONS,
    '8th': DIVISIONS // 2,
    '16th': DIVISIONS // 4,
    '32nd': DIVISIONS // 8,
    '64th': DIVISIONS // 16,
}
DUR_NAME = {
    'Whole': 'whole', 'Half': 'half', '4th': 'quarter', '8th': 'eighth',
    '16th': '16th', '32nd': '32nd', '64th': '64th',
}


def parse_duration(dur_str):
    out = {
        'base': '4th', 'dots': 0,
        'triplet': None, 'slur_start': False, 'grace': False,
        'divisions': DIVISIONS,
        'staccato': False, 'accent': False, 'tenuto': False,
    }
    for tok in dur_str.split(','):
        if tok in DUR_BASE:
            out['base'] = tok
        elif tok == 'Dotted':
            out['dots'] = 1
        elif tok == 'DblDotted':
            out['dots'] = 2
        elif tok == 'Triplet=First':
            out['triplet'] = 'first'
        elif tok == 'Triplet=End':
            out['triplet'] = 'end'
        elif tok == 'Triplet':
            out['triplet'] = 'middle'
        elif tok == 'Slur':
            out['slur_start'] = True
        elif tok == 'Grace':
            out['grace'] = True
        elif tok == 'Staccato':
            out['staccato'] = True
        elif tok == 'Accent':
            out['accent'] = True
        elif tok == 'Tenuto':
            out['tenuto'] = True
    base_div = DUR_BASE[out['base']]
    if out['dots'] == 1:
        base_div = base_div * 3 // 2
    elif out['dots'] == 2:
        base_div = base_div * 7 // 4
    if out['triplet'] is not None:
        base_div = base_div * 2 // 3
    out['divisions'] = base_div
    return out


# ---------------------------------------------------------------------------
# Lyrics
# ---------------------------------------------------------------------------
def tokenize_lyrics(text):
    text = text.replace('\\n', ' ').replace('\r', '').replace('\n', ' ')
    out = []
    i, n, cur = 0, len(text), ''
    cur_syllabic = 'single'
    while i < n:
        ch = text[i]
        if ch == '_':
            if out and out[-1]['kind'] == 'syllable':
                out[-1]['extend'] = out[-1].get('extend', 0) + 1
            else:
                out.append({'kind': 'extend'})
            i += 1
            while i < n and text[i] == ' ':
                i += 1
            continue
        if ch == '-':
            if cur:
                if cur_syllabic == 'single':
                    cur_syllabic = 'begin'
                elif cur_syllabic == 'end':
                    cur_syllabic = 'middle'
                out.append({'kind': 'syllable', 'text': cur, 'syllabic': cur_syllabic})
            cur = ''
            cur_syllabic = 'middle_after_hyphen'
            i += 1
            continue
        if ch == ' ':
            if cur:
                if cur_syllabic == 'middle_after_hyphen':
                    cur_syllabic = 'end'
                out.append({'kind': 'syllable', 'text': cur, 'syllabic': cur_syllabic})
            cur = ''
            cur_syllabic = 'single'
            i += 1
            continue
        cur += ch
        i += 1
    if cur:
        if cur_syllabic == 'middle_after_hyphen':
            cur_syllabic = 'end'
        out.append({'kind': 'syllable', 'text': cur, 'syllabic': cur_syllabic})
    for tok in out:
        if tok.get('syllabic') == 'middle_after_hyphen':
            tok['syllabic'] = 'middle'
    return out


# ---------------------------------------------------------------------------
# MusicXML helpers
# ---------------------------------------------------------------------------
DYNAMIC_TYPES = {
    'p', 'pp', 'ppp', 'pppp', 'pppppp',
    'mp', 'mf',
    'f', 'ff', 'fff', 'ffff',
    'sf', 'sfz', 'fp', 'sfp', 'rfz', 'fz',
}


def make_pretty_xml(root):
    rough = tostring(root, 'utf-8')
    parsed = minidom.parseString(rough)
    out = parsed.toprettyxml(indent='  ', encoding='UTF-8').decode('utf-8')
    lines = out.splitlines()
    # Strip blank lines that minidom inserts inside <note>, which break MuseScore
    cleaned = [l for l in lines if l.strip()]
    cleaned[0] = '<?xml version="1.0" encoding="UTF-8" standalone="no"?>'
    cleaned.insert(1,
        '<!DOCTYPE score-partwise PUBLIC '
        '"-//Recordare//DTD MusicXML 3.1 Partwise//EN" '
        '"http://www.musicxml.org/dtds/partwise.dtd">')
    return '\n'.join(cleaned) + '\n'


def time_signature_to_beats(sig):
    if sig == 'Common':
        return 4, 4, 4 * DIVISIONS
    if sig == 'AllaBreve':
        return 2, 2, 4 * DIVISIONS
    m = re.match(r'^(\d+)/(\d+)$', sig)
    if m:
        b, bt = int(m.group(1)), int(m.group(2))
        return b, bt, b * (4 * DIVISIONS // bt)
    return 4, 4, 4 * DIVISIONS


def has_opt(opts_set, name):
    """Check both 'Crescendo' and 'Crescendo=...' forms."""
    if name in opts_set:
        return True
    return any(o == name or o.startswith(name + '=') for o in opts_set)


def hairpin_state(opts_set):
    """Return 'crescendo', 'diminuendo', or None for a note's Opts."""
    if has_opt(opts_set, 'Crescendo'):
        return 'crescendo'
    if has_opt(opts_set, 'Decrescendo') or has_opt(opts_set, 'Diminuendo'):
        return 'diminuendo'
    return None


# ---------------------------------------------------------------------------
# Top-level: convert
# ---------------------------------------------------------------------------
def convert(text, output_path):
    header, staves = parse_nwctxt(text)
    title = header.get('Title', 'Untitled')
    composer = header.get('Author', '')
    lyricist = header.get('Lyricist', '')
    copyright_text = header.get('Copyright1', '')

    root = Element('score-partwise', version='3.1')

    work = SubElement(root, 'work')
    SubElement(work, 'work-title').text = title

    ident = SubElement(root, 'identification')
    if composer:
        SubElement(ident, 'creator', type='composer').text = composer
    if lyricist:
        SubElement(ident, 'creator', type='lyricist').text = lyricist
    if copyright_text:
        SubElement(ident, 'rights').text = copyright_text
    enc = SubElement(ident, 'encoding')
    SubElement(enc, 'software').text = 'nwctxt2musicxml'
    SubElement(enc, 'encoding-description').text = 'Converted from NoteWorthy Composer'

    part_list = SubElement(root, 'part-list')
    for i, st in enumerate(staves):
        sp = SubElement(part_list, 'score-part', id=f'P{i+1}')
        SubElement(sp, 'part-name').text = st['label'] or st['name'] or f'Part {i+1}'
        if st['instrument']:
            inst = SubElement(sp, 'score-instrument', id=f'P{i+1}-I1')
            SubElement(inst, 'instrument-name').text = st['instrument']
        midi_inst = SubElement(sp, 'midi-instrument', id=f'P{i+1}-I1')
        SubElement(midi_inst, 'midi-channel').text = str(min(max(st['midi_channel'], 1), 16))
        SubElement(midi_inst, 'midi-program').text = str(st['midi_program'] + 1)

    for i, st in enumerate(staves):
        part = SubElement(root, 'part', id=f'P{i+1}')
        build_part(part, st)

    xml = make_pretty_xml(root)
    with open(output_path, 'w', encoding='utf-8') as f:
        f.write(xml)
    return output_path


# ---------------------------------------------------------------------------
# Build a single part
# ---------------------------------------------------------------------------
def build_part(part_elt, staff):
    items = staff['items']

    clef = ('B', 4, 'G', 2)
    octave_shift = 0
    fifths = 0
    key_alters = {}
    beats, beat_type = 4, 4

    verse_tokens = {v: tokenize_lyrics(raw) for v, raw in staff['lyrics'].items()}
    verse_pos = {v: 0 for v in verse_tokens}

    pending_attribs = {'divisions': True, 'key': True, 'time': True, 'clef': True}
    pending_fermata = False
    measure_alters = {}
    last_tied = {}
    current_hairpin = None  # hairpin currently active for this part

    measures = [[]]
    for name, fields in items:
        if name == 'Bar':
            measures.append([])
            measures[-2].append(('BarStyle', fields))
        else:
            measures[-1].append((name, fields))
    if measures and not measures[-1]:
        measures.pop()

    for m_idx, m_items in enumerate(measures):
        measure_num = m_idx + 1
        measure_elt = SubElement(part_elt, 'measure', number=str(measure_num))

        # Pre-pass: extract attribute changes that go at the START
        pre_events = []
        post_events = []
        seen_music = False
        for ev in m_items:
            n, _ = ev
            if n in ('Clef', 'Key', 'TimeSig') and not seen_music:
                pre_events.append(ev)
            else:
                post_events.append(ev)
                if n in ('Note', 'Rest', 'Chord', 'RestChord'):
                    seen_music = True

        for n, f in pre_events:
            if n == 'Clef':
                clef_type = f.get('Type', 'Treble')
                octave_shift = OCTAVE_SHIFT.get(f.get('OctaveShift', ''), 0)
                if clef_type in CLEF_DEF:
                    clef = CLEF_DEF[clef_type]
                pending_attribs['clef'] = True
            elif n == 'Key':
                fifths, key_alters = parse_key_signature(f.get('Signature', ''))
                pending_attribs['key'] = True
            elif n == 'TimeSig':
                beats, beat_type, _ = time_signature_to_beats(f.get('Signature', '4/4'))
                pending_attribs['time'] = True

        if any(pending_attribs.values()):
            a = SubElement(measure_elt, 'attributes')
            if pending_attribs.get('divisions'):
                SubElement(a, 'divisions').text = str(DIVISIONS)
                pending_attribs['divisions'] = False
            if pending_attribs.get('key'):
                k = SubElement(a, 'key')
                SubElement(k, 'fifths').text = str(fifths)
                SubElement(k, 'mode').text = 'major'
                pending_attribs['key'] = False
            if pending_attribs.get('time'):
                t = SubElement(a, 'time')
                SubElement(t, 'beats').text = str(beats)
                SubElement(t, 'beat-type').text = str(beat_type)
                pending_attribs['time'] = False
            if pending_attribs.get('clef'):
                c = SubElement(a, 'clef')
                SubElement(c, 'sign').text = clef[2]
                SubElement(c, 'line').text = str(clef[3])
                if octave_shift == 1:
                    SubElement(c, 'clef-octave-change').text = '1'
                elif octave_shift == -1:
                    SubElement(c, 'clef-octave-change').text = '-1'
                pending_attribs['clef'] = False

        measure_alters = {}

        # Look ahead: identify next "music" event index after each event
        # so we can detect hairpin transitions cleanly
        for idx, (n, f) in enumerate(post_events):
            if n == 'BarStyle':
                style = f.get('Style', '')
                if style:
                    bl = SubElement(measure_elt, 'barline', location='right')
                    style_map = {
                        'Single': 'regular',
                        'Double': 'light-light',
                        'SectionOpen': 'heavy-light',
                        'Section Open': 'heavy-light',
                        'SectionClose': 'light-heavy',
                        'Section Close': 'light-heavy',
                        'MasterRepeatOpen': 'heavy-light',
                        'Master Repeat Open': 'heavy-light',
                        'MasterRepeatClose': 'light-heavy',
                        'Master Repeat Close': 'light-heavy',
                        'LocalRepeatOpen': 'heavy-light',
                        'LocalRepeatClose': 'light-heavy',
                    }
                    SubElement(bl, 'bar-style').text = style_map.get(style, 'regular')
                    if 'Repeat' in style and 'Open' in style:
                        SubElement(bl, 'repeat', direction='forward')
                    if 'Repeat' in style and 'Close' in style:
                        SubElement(bl, 'repeat', direction='backward')
                continue
            if n == 'Clef':
                clef_type = f.get('Type', 'Treble')
                octave_shift = OCTAVE_SHIFT.get(f.get('OctaveShift', ''), 0)
                if clef_type in CLEF_DEF:
                    clef = CLEF_DEF[clef_type]
                a = SubElement(measure_elt, 'attributes')
                c = SubElement(a, 'clef')
                SubElement(c, 'sign').text = clef[2]
                SubElement(c, 'line').text = str(clef[3])
                if octave_shift:
                    SubElement(c, 'clef-octave-change').text = str(octave_shift)
                continue
            if n == 'Key':
                fifths, key_alters = parse_key_signature(f.get('Signature', ''))
                a = SubElement(measure_elt, 'attributes')
                k = SubElement(a, 'key')
                SubElement(k, 'fifths').text = str(fifths)
                SubElement(k, 'mode').text = 'major'
                continue
            if n == 'TimeSig':
                beats, beat_type, _ = time_signature_to_beats(f.get('Signature', '4/4'))
                a = SubElement(measure_elt, 'attributes')
                t = SubElement(a, 'time')
                SubElement(t, 'beats').text = str(beats)
                SubElement(t, 'beat-type').text = str(beat_type)
                continue
            if n == 'Tempo':
                try:
                    bpm = int(f.get('Tempo', '120'))
                except ValueError:
                    bpm = 120
                base = f.get('Base', '4th')
                txt = f.get('Text', '')
                d = SubElement(measure_elt, 'direction', placement='above')
                dt = SubElement(d, 'direction-type')
                metro = SubElement(dt, 'metronome')
                SubElement(metro, 'beat-unit').text = DUR_NAME.get(base, 'quarter')
                SubElement(metro, 'per-minute').text = str(bpm)
                if txt:
                    dt2 = SubElement(d, 'direction-type')
                    SubElement(dt2, 'words').text = txt
                SubElement(d, 'sound', tempo=str(bpm * (DUR_BASE.get(base, DIVISIONS) / DIVISIONS)))
                continue
            if n == 'TempoVariance':
                style = f.get('Style', '')
                if style == 'Fermata':
                    pending_fermata = True
                else:
                    d = SubElement(measure_elt, 'direction', placement='above')
                    dt = SubElement(d, 'direction-type')
                    SubElement(dt, 'words').text = style
                continue
            if n == 'Dynamic':
                style = f.get('Style', 'mf')
                d = SubElement(measure_elt, 'direction', placement='below')
                dt = SubElement(d, 'direction-type')
                dyn = SubElement(dt, 'dynamics')
                if style in DYNAMIC_TYPES:
                    SubElement(dyn, style)
                else:
                    SubElement(dyn, 'other-dynamics').text = style
                continue
            if n == 'DynamicVariance':
                style = f.get('Style', '')
                d = SubElement(measure_elt, 'direction', placement='below')
                dt = SubElement(d, 'direction-type')
                if style == 'Crescendo':
                    SubElement(dt, 'wedge', type='crescendo')
                    current_hairpin = 'crescendo'
                elif style in ('Decrescendo', 'Diminuendo'):
                    SubElement(dt, 'wedge', type='diminuendo')
                    current_hairpin = 'diminuendo'
                else:
                    SubElement(dt, 'words').text = style
                continue
            if n in ('User', 'Ending', 'Flow'):
                continue

            # Note / Rest / Chord / RestChord
            opts = ''
            if n == 'Note' or n == 'Chord' or n == 'RestChord':
                opts = f.get('Opts', '')
            opts_set = set(opts.split(',')) if opts else set()
            note_hairpin = hairpin_state(opts_set)

            # ----- Hairpin transition handling -----
            if note_hairpin != current_hairpin:
                # Stop the previous wedge (if any)
                if current_hairpin is not None:
                    d = SubElement(measure_elt, 'direction', placement='below')
                    dt = SubElement(d, 'direction-type')
                    SubElement(dt, 'wedge', type='stop')
                # Start a new one if this note has hairpin opts
                if note_hairpin is not None:
                    d = SubElement(measure_elt, 'direction', placement='below')
                    dt = SubElement(d, 'direction-type')
                    SubElement(dt, 'wedge', type=note_hairpin)
                current_hairpin = note_hairpin

            if n == 'Rest':
                dur = parse_duration(f.get('Dur', '4th'))
                emit_rest(measure_elt, dur, pending_fermata)
                pending_fermata = False
                continue

            dur = parse_duration(f.get('Dur', '4th'))
            if n == 'Note':
                pos_list = [f.get('Pos', '0')]
            else:
                pos_field = f.get('Pos', '') or f.get('Pos2', '')
                pos_list = [p for p in pos_field.split(',') if p]
            emit_chord(
                measure_elt, pos_list, dur, opts_set, clef, octave_shift,
                measure_alters, key_alters,
                last_tied, pending_fermata,
                verse_tokens, verse_pos,
            )
            pending_fermata = False

        # End of measure: if a hairpin is still open and we hit a barline,
        # leave it open across the barline. NWC's note-level opts mean we
        # naturally close it the moment we see a non-hairpin note (next bar).


def pos_to_pitch(pos_str, clef, octave_shift, measure_alters, key_alters):
    acc, step_n, tied = parse_position(pos_str)
    letter, octave = steps_to_pitch(step_n, clef[0], clef[1], octave_shift)
    if acc:
        alter = ACC_TO_ALTER[acc]
        measure_alters[(letter, octave)] = alter
    elif (letter, octave) in measure_alters:
        alter = measure_alters[(letter, octave)]
    elif letter in key_alters:
        alter = key_alters[letter]
    else:
        alter = 0
    return letter, octave, alter, tied


def add_pitch(note_elt, letter, octave, alter):
    pitch = SubElement(note_elt, 'pitch')
    SubElement(pitch, 'step').text = letter
    if alter:
        SubElement(pitch, 'alter').text = str(int(alter))
    SubElement(pitch, 'octave').text = str(octave)


def emit_rest(measure_elt, dur, fermata):
    note = SubElement(measure_elt, 'note')
    SubElement(note, 'rest')
    SubElement(note, 'duration').text = str(dur['divisions'])
    SubElement(note, 'voice').text = '1'
    SubElement(note, 'type').text = DUR_NAME.get(dur['base'], 'quarter')
    for _ in range(dur['dots']):
        SubElement(note, 'dot')
    if dur['triplet']:
        tm = SubElement(note, 'time-modification')
        SubElement(tm, 'actual-notes').text = '3'
        SubElement(tm, 'normal-notes').text = '2'
    notations = None
    if fermata:
        notations = SubElement(note, 'notations')
        SubElement(notations, 'fermata')
    if dur['triplet'] in ('first', 'end'):
        if notations is None:
            notations = SubElement(note, 'notations')
        if dur['triplet'] == 'first':
            SubElement(notations, 'tuplet', type='start', number='1')
        else:
            SubElement(notations, 'tuplet', type='stop', number='1')


def emit_chord(measure_elt, pos_list, dur, opts_set, clef, octave_shift,
               measure_alters, key_alters, last_tied, fermata,
               verse_tokens, verse_pos):
    if not pos_list:
        return
    is_first = True
    for pos in pos_list:
        letter, octave, alter, tied = pos_to_pitch(
            pos, clef, octave_shift, measure_alters, key_alters)
        note = SubElement(measure_elt, 'note')
        if not is_first:
            SubElement(note, 'chord')
        add_pitch(note, letter, octave, alter)
        SubElement(note, 'duration').text = str(dur['divisions'])
        was_tied_in = last_tied.pop((letter, octave), False)
        if was_tied_in:
            SubElement(note, 'tie', type='stop')
        if tied:
            SubElement(note, 'tie', type='start')
            last_tied[(letter, octave)] = True
        SubElement(note, 'voice').text = '1'
        SubElement(note, 'type').text = DUR_NAME.get(dur['base'], 'quarter')
        for _ in range(dur['dots']):
            SubElement(note, 'dot')
        if dur['triplet']:
            tm = SubElement(note, 'time-modification')
            SubElement(tm, 'actual-notes').text = '3'
            SubElement(tm, 'normal-notes').text = '2'
            if dur['base'] in DUR_NAME:
                SubElement(tm, 'normal-type').text = DUR_NAME[dur['base']]
        if 'Stem=Up' in opts_set:
            SubElement(note, 'stem').text = 'up'
        elif 'Stem=Down' in opts_set:
            SubElement(note, 'stem').text = 'down'
        if is_first:
            beam_type = None
            if 'Beam=First' in opts_set:
                beam_type = 'begin'
            elif 'Beam=End' in opts_set:
                beam_type = 'end'
            elif 'Beam' in opts_set:
                beam_type = 'continue'
            if beam_type:
                b = SubElement(note, 'beam', number='1')
                b.text = beam_type

        notations = None
        def get_notations():
            nonlocal notations
            if notations is None:
                notations = SubElement(note, 'notations')
            return notations
        if was_tied_in:
            SubElement(get_notations(), 'tied', type='stop')
        if tied:
            SubElement(get_notations(), 'tied', type='start')
        if dur.get('slur_start') and is_first:
            SubElement(get_notations(), 'slur', type='start', number='1')
        if fermata and is_first:
            SubElement(get_notations(), 'fermata')
        # Tuplet brackets — emit on first chord member only
        if is_first and dur['triplet'] in ('first', 'end'):
            if dur['triplet'] == 'first':
                SubElement(get_notations(), 'tuplet', type='start', number='1', bracket='yes')
            else:
                SubElement(get_notations(), 'tuplet', type='stop', number='1')
        if is_first:
            arts = []
            if dur.get('staccato') or 'Staccato' in opts_set:
                arts.append('staccato')
            if dur.get('accent') or 'Accent' in opts_set:
                arts.append('accent')
            if dur.get('tenuto') or 'Tenuto' in opts_set:
                arts.append('tenuto')
            if arts:
                articulations = SubElement(get_notations(), 'articulations')
                for a in arts:
                    SubElement(articulations, a)
        if is_first and not was_tied_in:
            for verse, tokens in verse_tokens.items():
                idx = verse_pos[verse]
                while idx < len(tokens) and tokens[idx]['kind'] == 'extend':
                    idx += 1
                if idx < len(tokens):
                    tok = tokens[idx]
                    lyric_elt = SubElement(note, 'lyric', number=str(verse))
                    SubElement(lyric_elt, 'syllabic').text = tok.get('syllabic', 'single')
                    SubElement(lyric_elt, 'text').text = tok['text']
                    if tok.get('extend'):
                        SubElement(lyric_elt, 'extend')
                    verse_pos[verse] = idx + 1
        is_first = False


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    if len(sys.argv) < 3:
        print("Usage: nwctxt2musicxml.py input.nwc output.musicxml")
        sys.exit(1)
    convert(load_nwctxt(sys.argv[1]), sys.argv[2])
    print(f"Wrote {sys.argv[2]}")


if __name__ == '__main__':
    main()
