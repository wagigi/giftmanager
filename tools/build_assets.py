"""Download the third-party front-end assets and serve them from app/static/vendor/.

Tailwind and Font Awesome are reduced to the classes the app uses: every word found
in the templates, the app's own JavaScript and the Python modules counts as used, and
a CSS rule is kept only when all the classes of one of its selectors are used. Run it
again (from the repo root, network needed) after adding a Tailwind class or an icon
that no page used before, then commit the files it writes (when one changed, it also
bumps CACHE_NAME in sw.js, which serves them cache-first):

    python tools/build_assets.py

A class built from pieces (`bg-{{ color }}`, `'text-' + x`) is not seen: write class
names in full.
"""
import hashlib
import re
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / 'app'
VENDOR = APP / 'static' / 'vendor'

TAILWIND_URL = 'https://cdn.jsdelivr.net/npm/tailwindcss@2.2.19/dist/tailwind.min.css'
FA_BASE = 'https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.5.1'
FA_FONTS = ['fa-solid-900.woff2', 'fa-brands-400.woff2']  # styles used: fas / fa-solid and fab
SORTABLE_URL = 'https://cdnjs.cloudflare.com/ajax/libs/Sortable/1.14.0/Sortable.min.js'

# sha256 of each download: a CDN serving other bytes stops the build. Update a hash only
# when changing the version above.
SHA256 = {
    TAILWIND_URL: 'b6ad97402eddb903e7a5d7a73ee47a679204efbdda4521a391cbad9df509b932',
    f'{FA_BASE}/css/all.min.css': 'c22cfb6520a7fdbb738632834019acf47c78b1279462c0eb4cb83bae83ecb5a7',
    f'{FA_BASE}/webfonts/fa-solid-900.woff2': '9fc85f3a4544ab0d570c7f8f9bbb88db8d92c359b2707580ea8b07c75673eae2',
    f'{FA_BASE}/webfonts/fa-brands-400.woff2': '3a8924cd5203a28628716aedb5cef0943da4c3b44e3ffcee90ab06387b41c490',
    SORTABLE_URL: '0ea5a6fbfbf5434b606878533cb7a66bcf700f0f08afe908335d0978fb63ad94',
}


def fetch(url):
    with urllib.request.urlopen(url, timeout=60) as response:
        data = response.read()
    digest = hashlib.sha256(data).hexdigest()
    print(f'{url}  sha256={digest}')
    if digest != SHA256.get(url):
        sys.exit(f'Unexpected content for {url} (expected sha256 {SHA256.get(url)}): nothing written')
    return data


def used_words():
    """Every word that could be a class name in the templates, the app's JS and Python."""
    files = list((APP / 'templates').rglob('*.html')) + list(APP.glob('*.py'))
    files += [p for p in (APP / 'static').rglob('*.js') if VENDOR not in p.parents]
    words = set()
    for path in files:
        words.update(re.findall(r'[^\s"\'<>=`{}(),;+]+', path.read_text(encoding='utf-8')))
    return words


# --- a small parser for minified CSS: rules, @media/@supports groups, other at-rules ---

def _skip_string(css, i):
    quote = css[i]
    i += 1
    while css[i] != quote:
        i += 2 if css[i] == '\\' else 1
    return i + 1


def _find_top(css, i, stops):
    """Index of the first character in stops outside strings, comments, () and []."""
    depth = 0
    while i < len(css):
        c = css[i]
        if c in '"\'':
            i = _skip_string(css, i)
            continue
        if css.startswith('/*', i):
            i = css.index('*/', i) + 2
            continue
        if c in '([':
            depth += 1
        elif c in ')]':
            depth -= 1
        elif depth == 0 and c in stops:
            return i
        i += 1
    return i


def _matching_brace(css, i):
    """Index of the } closing the { at css[i]."""
    depth = 0
    while True:
        c = css[i]
        if c in '"\'':
            i = _skip_string(css, i)
            continue
        if css.startswith('/*', i):
            i = css.index('*/', i) + 2
            continue
        if c == '{':
            depth += 1
        elif c == '}':
            depth -= 1
            if depth == 0:
                return i
        i += 1


def parse(css, i=0):
    nodes = []
    while i < len(css):
        while i < len(css) and css[i].isspace():
            i += 1
        if i >= len(css):
            break
        if css.startswith('/*', i):
            j = css.index('*/', i) + 2
            nodes.append(('comment', css[i:j]))
            i = j
            continue
        if css[i] == '}':
            return nodes, i + 1
        j = _find_top(css, i, '{;}')
        prelude = css[i:j].strip()
        if j >= len(css) or css[j] != '{':
            nodes.append(('statement', prelude + ';'))
            i = j + 1
            continue
        if re.match(r'@(media|supports)\b', prelude):
            children, i = parse(css, j + 1)
            nodes.append(('group', prelude, children))
        else:
            k = _matching_brace(css, j)
            nodes.append(('at' if prelude.startswith('@') else 'rule', prelude, css[j + 1:k]))
            i = k + 1
    return nodes, i


def _split_top(text, sep=','):
    parts, start, depth = [], 0, 0
    for i, c in enumerate(text):
        if c in '([':
            depth += 1
        elif c in ')]':
            depth -= 1
        elif c == sep and depth == 0:
            parts.append(text[start:i])
            start = i + 1
    parts.append(text[start:])
    return parts


def _unescape(name):
    def repl(m):
        esc = m.group(0)[1:]
        hexa = esc.rstrip(' ')
        if re.fullmatch(r'[0-9a-fA-F]{1,6}', hexa):
            return chr(int(hexa, 16))
        return esc
    return re.sub(r'\\(?:[0-9a-fA-F]{1,6} ?|.)', repl, name)


def _classes(selector):
    # Classes inside :not() do not have to be present for the rule to apply
    selector = re.sub(r':not\((?:[^()]|\([^()]*\))*\)', '', selector)
    return [_unescape(m) for m in re.findall(r'\.((?:\\[0-9a-fA-F]{1,6} ?|\\.|[\w-])+)', selector)]


def purge(nodes, words, drop_font_face=()):
    out = []
    for node in nodes:
        kind = node[0]
        if kind == 'comment':
            if node[1].startswith('/*!'):  # license headers
                out.append(node[1] + '\n')
        elif kind == 'statement':
            out.append(node[1])
        elif kind == 'group':
            inner = purge(node[2], words, drop_font_face)
            if inner:
                out.append(f'{node[1]}{{{inner}}}')
        elif kind == 'at':
            if node[1] == '@font-face' and any(f in node[2] for f in drop_font_face):
                continue
            out.append(f'{node[1]}{{{node[2]}}}')
        else:
            kept = [s for s in _split_top(node[1]) if all(c in words for c in _classes(s))]
            if kept:
                out.append(f'{",".join(kept)}{{{node[2]}}}')
    return ''.join(out)


def drop_unused_keyframes(css):
    """Remove the top-level @keyframes no remaining rule refers to."""
    keyframes = re.compile(r'@(?:-webkit-)?keyframes\s+([\w-]+)\{(?:[^{}]|\{[^{}]*\})*\}')
    rest = keyframes.sub('', css)
    return keyframes.sub(
        lambda m: m.group(0) if re.search(r'(?<![\w-])' + re.escape(m.group(1)) + r'(?![\w-])', rest) else '',
        css)


def write(path, data):
    """Write the file; True when its content changed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        data = data.encode('utf-8')
    changed = not path.exists() or path.read_bytes() != data
    path.write_bytes(data)
    print(f'  -> {path.relative_to(ROOT)} ({len(data) / 1024:.1f} KiB){"" if changed else " unchanged"}')
    return changed


def bump_cache_name():
    """The service worker serves these files cache-first: a new cache name makes it fetch them again."""
    sw = APP / 'static' / 'sw.js'
    text = sw.read_text(encoding='utf-8')
    new, count = re.subn(r"(const CACHE_NAME = '[\w-]*?-v)(\d+)'",
                         lambda m: f"{m.group(1)}{int(m.group(2)) + 1}'", text, count=1)
    if not count:
        sys.exit('CACHE_NAME not found in sw.js: bump it by hand')
    sw.write_text(new, encoding='utf-8')
    name = re.search(r"CACHE_NAME = (\S+);", new).group(1)
    print(f'  -> {sw.relative_to(ROOT)}: CACHE_NAME = {name}')


def main():
    words = used_words()
    changed = []

    tailwind = fetch(TAILWIND_URL).decode('utf-8')
    changed.append(write(VENDOR / 'tailwind.min.css', drop_unused_keyframes(purge(parse(tailwind)[0], words))))

    fa = fetch(f'{FA_BASE}/css/all.min.css').decode('utf-8')
    fa = re.sub(r',url\(\.\./webfonts/[\w-]+\.ttf\) ?format\("truetype"\)', '', fa)  # woff2 is enough
    fa = purge(parse(fa)[0], words, drop_font_face=('fa-regular-400', 'fa-v4compatibility'))
    changed.append(write(VENDOR / 'fontawesome' / 'css' / 'all.min.css', drop_unused_keyframes(fa)))
    for font in FA_FONTS:
        changed.append(write(VENDOR / 'fontawesome' / 'webfonts' / font, fetch(f'{FA_BASE}/webfonts/{font}')))

    changed.append(write(VENDOR / 'Sortable.min.js', fetch(SORTABLE_URL)))
    if any(changed):
        bump_cache_name()
    return 0


if __name__ == '__main__':
    sys.exit(main())
