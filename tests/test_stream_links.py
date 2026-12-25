import pytest

from clipper.links import parse_stream_links


def test_specific_youtube_and_twitch_links():
    items=parse_stream_links('https://youtu.be/VkRRoLGKX-o?t=2\nhttps://www.twitch.tv/IlloJuan','GTA V')
    assert [c.platform for c in items]==['youtube','twitch']
    assert items[0].url=='https://www.youtube.com/watch?v=VkRRoLGKX-o'
    assert items[1].url=='https://www.twitch.tv/illojuan'
    assert all(c.manual for c in items)


def test_channel_live_urls_and_deduplication():
    items=parse_stream_links('youtube.com/@creator/live\nhttps://www.youtube.com/@creator/live\nhttps://www.youtube.com/live/VkRRoLGKX-o')
    assert len(items)==2
    assert items[1].url.endswith('watch?v=VkRRoLGKX-o')


@pytest.mark.parametrize('url',['https://kick.com/someone','https://youtube.com.evil.test/watch?v=VkRRoLGKX-o',
    'http://127.0.0.1:8765/','https://twitch.tv/videos/123','https://user:password@youtube.com/watch?v=VkRRoLGKX-o',
    'https://twitch.tv/directory','https://www.youtube.com/shorts/VkRRoLGKX-o'])
def test_rejects_non_live_destinations_and_other_hosts(url):
    with pytest.raises(ValueError): parse_stream_links(url)


def test_blank_links_keep_automatic_discovery():
    assert parse_stream_links(' \n\n')==[]


def test_caps_specific_streams_at_six():
    with pytest.raises(ValueError,match='six'):
        parse_stream_links('\n'.join('https://twitch.tv/channel'+str(i) for i in range(7)))
