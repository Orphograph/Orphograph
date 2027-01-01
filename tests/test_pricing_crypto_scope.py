from pathlib import Path

PAGE = (Path(__file__).resolve().parents[1] / "web" / "pricing.html").read_text()
FEATURED = PAGE.split('class="tier featured"', 1)[1].split('class="tier"', 1)[0]
SKU = 'href="/pay/crypto?plan=pack_50"'


def test_subscription_does_not_link_directly_to_pack_checkout():
    assert SKU not in FEATURED
    assert PAGE.count(SKU) == 1


def test_subscription_calls_crypto_a_separate_one_time_product():
    assert 'href="#pack-of-two-hundred"' in FEATURED
    assert 'separate one-time $20 Pack of Two Hundred' in FEATURED
    assert "for that pack, not a subscription." in FEATURED
    assert 'aria-label="Pay with crypto for the one-time $20 pack"' in FEATURED


def test_pack_anchor_stays_at_the_correct_product():
    before, pack = PAGE.split('id="pack-of-two-hundred"', 1)
    assert PAGE.count('id="pack-of-two-hundred"') == 1
    assert 'Pack of Two Hundred</div>' in before.rsplit('<div class="tier">', 1)[-1]
    assert 'no subscription.' in pack[:pack.index(SKU)]
    assert "200 anchor credits" in pack[:pack.index(SKU)]


def test_card_actions_stay_on_subscription_and_fallback_is_clear():
    assert 'id="buy-personal"' in FEATURED
    assert 'id="notify-personal"' in FEATURED
    assert "Standing Order card checkout is currently unavailable." in FEATURED
    assert "Crypto checkout remains open above." not in FEATURED


def test_narrow_pricing_stylesheet_is_served(tmp_path):
    import _srv

    for server in _srv.server_processes(tmp_path, stub_calendars=True):
        status, page, _ = _srv.request(server, "/pricing")
        assert status == 200 and b"/css/pricing-fit.css?v=1" in page
        status, css, _ = _srv.request(server, "/css/pricing-fit.css?v=1")
        assert status == 200 and b"grid-template-columns: minmax(0, 1fr)" in css
