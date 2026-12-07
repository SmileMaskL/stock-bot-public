from unittest.mock import patch
from unittest.mock import MagicMock
import pytest
import main
import kis_api

def test_disabled_host_cannot_construct_bot(tmp_path):
    (tmp_path/'.trading-disabled').write_text('github')
    with patch.object(main, '__file__', str(tmp_path/'main.py')), patch.object(main,'build_bot') as build:
        assert main.main([]) == 3
        build.assert_not_called()

@pytest.mark.parametrize('idempotent', [True, False])
def test_marker_blocks_post_before_network(tmp_path, idempotent):
    (tmp_path/'.trading-disabled').write_text('github')
    client=kis_api.KISClient.__new__(kis_api.KISClient)
    client.base_url='https://example.invalid'
    client.throttle=MagicMock()
    client._headers=MagicMock(return_value={})
    client.session=MagicMock()
    with patch.object(kis_api, '__file__', str(tmp_path/'kis_api.py')):
        with pytest.raises(kis_api.OrderBlockedError):
            client.request('POST','/order','dummy',idempotent=idempotent)
    client.session.post.assert_not_called()
