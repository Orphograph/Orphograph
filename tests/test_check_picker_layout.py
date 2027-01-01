from pathlib import Path
import re

WEB=Path(__file__).resolve().parents[1]/"web"

def test_check_file_picker_has_a_native_label():
    page=(WEB/"check.html").read_text()
    assert re.search(r'<label for="chk-file">[^<]+</label>',page)
    assert '<input id="chk-file" type="file">' in page

def test_check_file_picker_assets_bound_to_current_style():
    page=(WEB/"check.html").read_text()
    css=(WEB/"verify-js.css").read_text()
    assert 'href="/verify-js.css?v=2"' in page
    assert re.search(r'#chk-form #chk-file\s*\{[^}]*max-inline-size:\s*100%',css)
