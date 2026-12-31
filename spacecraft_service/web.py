"""Render the public page for selected distant spacecraft.

Call render(db, previews) once when a release is published. The page carries an
explicit selection of public fields. Orbit tables, station coordinates, MPC
records and lists of observations stay on the server. The browser requests
positions, image pairs and MPC files from the URL that serves the page.
"""

import json
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
EXAMPLE_SITES = ('TTU', '500', 'C32', 'V36')

# Only the fields listed here reach the page.
TARGET = ('name', 'cospar', 'start', 'end', 'latest')
COLLECTION = ('key', 'role', 'label', 'file', 'positions', 'fitted', 'source', 'fit_from_utc')
REPORT = ('id', 'url', 'first', 'last', 'positions', 'fitted')
PROVENANCE = {
    'prior': ('source', 'url', 'type', 'epoch_tt', 'observations_through', 'role'),
    'seed': ('source', 'url', 'role'),
    'identifications': ('note', 'url'),
    'reference_data': ('planetary_ephemeris', 'stations'),
}

FILE_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._+-]*')
PREVIEW = re.compile(r'\?preview=[^\s/\\"<>]+')
WEB_ADDRESS = re.compile(r'https?://\S+')
LOCAL_PATH = re.compile(r'(?<![\w./:-])~?/[\w.+-]+/|\bfile:/')


def clean(value):
    """Check one public value. A list or a local path points to a wrong input record."""
    if not isinstance(value, (str, int, float)):
        raise ValueError(f'Expected a single public value, not {type(value).__name__}')
    if isinstance(value, str) and LOCAL_PATH.search(WEB_ADDRESS.sub('', value)):
        raise ValueError(f'Local path in a public field: {value}')
    return value


def public(record, fields):
    """Copy the listed fields that have a value."""
    return {name: clean(record[name]) for name in fields if record.get(name) is not None}


def public_report(report):
    return {**public(report, REPORT), 'stations': [clean(code) for code in report.get('stations') or []]}


def public_collection(collection):
    item = {'positions': 0, 'fitted': 0, **public(collection, COLLECTION)}
    if 'file' in item and not FILE_NAME.fullmatch(item['file']):
        raise ValueError(f"Not a plain file name: {item['file']}")
    # Survey records grow with every pair. Only outside reports are listed one by one.
    if item.get('role') != 'survey':
        item['reports'] = [public_report(report) for report in collection.get('reports') or []]
    return item


def thumbnail(frame):
    item = public(frame, ('src', 'utc'))
    if 'src' in item and not PREVIEW.fullmatch(item['src']):
        raise ValueError(f"Not a preview address: {item['src']}")
    item['marks'] = [point and [float(value) for value in point] for point in frame.get('marks') or []]
    return item


def public_pairs(preview):
    """Keep what the card shows. The inspector requests each complete pair.

    The MPC records of a pair contain the camera location, so they stay out of the page.
    """
    item = {'count': int(preview.get('count') or 0)}
    latest = preview.get('latest')
    if item['count'] and latest:
        item['latest'] = {**public(latest, ('field', 'camera')),
                          'science': [thumbnail(frame) for frame in latest['science'][:2]]}
    return item


def public_object(target, preview):
    provenance = target.get('provenance') or {}
    collections = [public_collection(c) for c in provenance.get('collections') or []]
    item = {
        **public(target, TARGET),
        **public(provenance, ('recovery_note',)),
        'suspended': bool(target.get('suspended')) or target.get('status') == 'suspended',
        'collections': collections,
        'note': describe_fit(target, collections),
        'pairs': public_pairs(preview or {}),
    }
    for name, fields in PROVENANCE.items():
        if provenance.get(name):
            item[name] = public(provenance[name], fields)
    epoch = (target.get('dynamics') or {}).get('epoch_tt')
    if epoch:
        item['epoch'] = clean(epoch)[:16].replace('T', ' ')
    return item


def amount(number, unit):
    return f'{number} {unit}' if number == 1 else f'{number} {unit}s'


def describe_fit(target, collections):
    """Summarize one fit from the fields that are present. Some fits have no survey data."""
    survey = [c for c in collections if c.get('role') == 'survey']
    used, total = sum(c['fitted'] for c in survey), sum(c['positions'] for c in survey)
    other = sum(c['fitted'] for c in collections if c.get('role') != 'survey')
    sources = []
    if used:
        # The survey keeps both positions of a pair or neither.
        pairs = amount(total // 2, 'pair') if used == total else f'{used // 2} of the {total // 2} pairs'
        sources.append(f'{pairs} from NMW-TexasTech')
    if other:
        sources.append(f'{amount(other, "position")} from other observatories')
    parts = [f'We fit the orbit to {" and ".join(sources)}.'] if sources else []
    if used and len(target.get('survey_nights',[]))==1:
        parts.append('The survey pairs cover one night ('+target['survey_nights'][0]+').')
    if not used:
        parts.append('No NMW-TexasTech position enters this fit.')
    model = target.get('dynamics') or {}
    if model.get('impulses'):
        epochs = ', '.join(item['assumed_utc'][:19].replace('T',' ') for item in model['impulses'])
        parts.append('To connect the observations across gaps, the fit allows velocity changes at '
                     +epochs+' UTC. These times are assumed. The observations do not establish '
                     'when or whether a maneuver occurred.')
    kind, ratio = model.get('pressure_parameter'), model.get('solar_pressure_area_mass_m2_kg')
    if kind == 'fixed':
        parts.append('A maneuver after the last observation could move the spacecraft away from this prediction.')
    if ratio is not None:
        state = f'{kind} at ' if kind else ''
        parts.append(f'The effective area-to-mass ratio for solar pressure is {state}{ratio:.5f} m^2/kg.')
    return clean(' '.join(parts))


def describe_method(db):
    """Explain the calculation that all targets share."""
    step = db.get('step')
    every = f' every {step:g} seconds' if step else ''
    return {
        'heading': 'How positions are calculated',
        'paragraphs': [
            'We use weighted least squares to fit the position and velocity relative to Earth at a reference epoch. '
            'The fit reduces the influence of outliers and repeated measurements from a single station on one night. '
            'For NMW-TexasTech we allow one second of timing uncertainty along the path.',
            'We integrate the equations of motion with the adaptive Runge-Kutta method in GSL (rk8pd). '
            'The model accounts for the uneven gravity of the Earth (J2, J3, J4 and rotating C22 and S22 terms) '
            'and the gravitational pull of the Sun, Moon, Venus, Jupiter and Saturn. Their positions come from '
            'JPL DE440s. Sunlight pushes the spacecraft away from the Sun. We reduce this force in the shadow of '
            'the Earth. Where indicated, we fit a velocity change at an assumed time in a gap. '
            'Otherwise we integrate a continuous orbit.',
            f'We tabulate the trajectories{every}. For the requested exposure midpoint we use cubic '
            'interpolation, subtract the position of the observing site on the rotating Earth and iterate the '
            'light travel time calculation twice. The result is astrometric right ascension and declination in '
            'the J2000 frame. To compute the sky motion we compare directions one second before and after the '
            'midpoint. Times entered as calendar dates or Julian dates are UTC. The calculation uses Terrestrial '
            'Time (TT) for orbital motion.',
            'We propagate our fitted orbit beyond the last observation. The available dates show how far '
            'we have calculated positions. Accuracy can deteriorate much sooner. A suspended spacecraft '
            'has no predictions until a new orbit solution is validated. '
            'Neither a positional coincidence nor a small residual in the fit guarantees an identification.',
        ],
    }


def snapshot(db, previews):
    """Collect the public data of one release."""
    sites = db.get('sites') or ()
    return {
        'release': clean(db['release']),
        'sites': [code for code in EXAMPLE_SITES if code in sites] or ['TTU'],
        'objects': [public_object(target, (previews or {}).get(target['cospar'])) for target in db['objects']],
        'method': describe_method(db),
    }


def render(db, previews):
    """Return the complete page as ASCII text."""
    data = json.dumps(snapshot(db, previews), separators=(',', ':'), allow_nan=False)
    # Escape the characters that could end the script element or start markup.
    data = data.replace('&', '\\u0026').replace('<', '\\u003c').replace('>', '\\u003e')
    page = (HERE / 'template.html').read_text(encoding='ascii')
    script = (HERE / 'app.js').read_text(encoding='ascii')
    return page.replace('__SCRIPT__', script, 1).replace('__SNAPSHOT__', data, 1)
