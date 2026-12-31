import pytest

from src.voice.speakable import to_speakable


@pytest.mark.parametrize("written, spoken", [
    # Addresses are what this assistant says most, and what TTS mangles most.
    ("Open 192.168.1.1 in a browser.", "Open 192 dot 168 dot 1 dot 1 in a browser."),
    ("Use the 10.0.0.0/24 subnet.", "Use the 10 dot 0 dot 0 dot 0 slash 24 subnet."),
    ("Go to http://www.routerlogin.net, then log in.", "Go to routerlogin dot net, then log in."),
    ("Visit tplinkwifi.net/webpages/login.html.", "Visit tplinkwifi dot net slash webpages slash login dot html."),
    ("Try 8.8.8.8.", "Try 8 dot 8 dot 8 dot 8."),

    ("Hold it for 10-15 seconds.", "Hold it for 10 to 15 seconds."),
    ("Pick the 2.4 GHz or 5GHz band.", "Pick the 2.4 gigahertz or 5 gigahertz band."),
    ("You should see about 300Mbps.", "You should see about 300 megabits per second."),

    ("Go to **Advanced > Wireless** and click `Save`.", "Go to Advanced, then Wireless and click Save."),
    ("- Press **Reset**", "Press Reset"),
    ("See [the guide](https://example.com/a) first.", "See the guide first."),
    ("The R7000 & RAX10 both work ✅.", "The R7000 and RAX10 both work ."),
])
def test_rewrites_what_a_voice_would_stumble_over(written, spoken):
    assert to_speakable(written) == spoken


@pytest.mark.parametrize("text", [
    "WPA2-PSK is best, and 802.11ac works too.",
    "Run copy running-config startup-config.",
    "That was on 2026-12-31.",
    "Version 1.0.9 fixed it.",
    "Is it the R7000 or the C1200?",
])
def test_leaves_ordinary_text_alone(text):
    assert to_speakable(text) == text
