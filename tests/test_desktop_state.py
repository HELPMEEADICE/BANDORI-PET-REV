import pytest

from bandori_platform import desktop_state


@pytest.mark.parametrize('process,title,expected', [
    ('settings_process.exe', 'BandoriPet · 优化版体验', 'desktop'),
    ('python.exe', 'BandoriPet Settings', 'desktop'),
    ('herdr.exe', 'BANDORI-PET-REV', 'desktop'),
    ('code.exe', 'Bandori - workspace', 'coding'),
    ('powershell.exe', 'Bandori task', 'coding'),
    ('chrome.exe', 'Bandori wiki', 'web'),
    ('firefox.exe', 'BANDORI-PET-REV - GitHub', 'coding'),
    ('winword.exe', '原神攻略', 'writing'),
    ('discord.exe', 'Genshin group', 'chatting'),
    ('vlc.exe', 'Bandori concert', 'media'),
    ('bandoriclient.exe', 'BanG Dream!', 'gaming'),
    ('unknown.exe', 'Genshin Impact', 'gaming'),
])
def test_application_identity_beats_game_words_in_content(monkeypatch, process, title, expected):
    monkeypatch.setattr(desktop_state, '_foreground_window_info', lambda: {
        'process_name': process, 'title': title,
    })
    monkeypatch.setattr(desktop_state, '_idle_seconds', lambda: 0)
    assert desktop_state.current_desktop_state()['state'] == expected


def test_inactive_input_still_takes_priority_over_application(monkeypatch):
    monkeypatch.setattr(desktop_state, '_foreground_window_info', lambda: {
        'process_name': 'genshinimpact.exe', 'title': 'Genshin Impact',
    })
    monkeypatch.setattr(desktop_state, '_idle_seconds', lambda: 300)
    assert desktop_state.current_desktop_state()['state'] == 'idle'
