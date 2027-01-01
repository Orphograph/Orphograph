"""Keep attempted routes, received proofs and confirmation separate."""
from pathlib import Path
import re
import sys
import xml.etree.ElementTree as ET
import pytest
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'server'))
import blog
import _sitetext
SLUG = 'why-5-opentimestamps-calendars-not-1'
SUMMARY = 'Five configured submission addresses normally reach four upstream calendars in three operator groups. Proof availability and Bitcoin confirmation are not guaranteed.'

def text_surfaces():
    yield 'markdown', (ROOT / 'content/blog' / f'{SLUG}.md').read_text(), '.md'
    yield 'static HTML', (ROOT / 'web/blog' / f'{SLUG}.html').read_text(), '.html'
    yield 'runtime HTML', blog.render_post_html(SLUG), '.html'
    atom = ET.parse(ROOT / 'web/blog/atom.xml')
    entry = next(e for e in atom.findall('{*}entry') if e.findtext('{*}id').endswith(f'/{SLUG}.html'))
    yield 'archived Atom body', entry.findtext('{*}content'), '.html'

@pytest.mark.parametrize('surface', list(text_surfaces()), ids=lambda s:s[0])
def test_calendar_claim_bounds(surface):
    name, raw, suffix = surface
    flat = _sitetext.flat(raw,suffix).lower()
    for expected in ('five configured submission addresses','four upstream calendars','three operator groups','fewer proof files','a pending proof may never upgrade','independently validated bitcoin chain data','shared failure modes'):
        assert expected in flat, (name,expected)
    for prohibited in ('one in 160,000','one in 8,000','95%','contains five','carries five proof files','no single point of failure','all five would have to fail simultaneously','at least four different transactions','rare enough to ignore','five-proof receipt is the only receipt'):
        assert prohibited not in flat, (name,prohibited)

def test_summary_and_date_all_surfaces():
    post = blog.get_post(SLUG)
    assert post['summary'] == SUMMARY
    meta, _ = blog._parse_front_matter((ROOT / 'content/blog' / f'{SLUG}.md').read_text())
    assert meta['description'] == SUMMARY
    html = (ROOT/'web/blog'/f'{SLUG}.html').read_text()
    assert html.count(SUMMARY) == 4
    for file in ('atom.xml','rss.xml'):
        root = ET.parse(ROOT/'web/blog'/file)
        if file=='atom.xml':
            entry=next(e for e in root.findall('{*}entry') if e.findtext('{*}id').endswith(f'/{SLUG}.html'))
            assert entry.findtext('{*}summary') == SUMMARY
            assert entry.findtext('{*}updated') == '2026-12-24T00:00:00Z'
        else:
            entry=next(e for e in root.findall('.//item') if e.findtext('link').endswith(f'/{SLUG}.html'))
            assert entry.findtext('description')==SUMMARY
    assert SUMMARY in (ROOT/'web/blog/index.html').read_text()
    live=ET.fromstring(blog.atom_feed_xml())
    entry=next(e for e in live.findall('{*}entry') if e.findtext('{*}id').endswith('/'+SLUG))
    assert entry.findtext('{*}summary')==SUMMARY
    assert entry.findtext('{*}updated')=='2026-12-24T00:00:00Z'
