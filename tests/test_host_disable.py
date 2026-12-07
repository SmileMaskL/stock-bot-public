from unittest.mock import patch
import main

def test_disabled_host_cannot_construct_bot(tmp_path):
    (tmp_path/'.trading-disabled').write_text('github')
    with patch.object(main, '__file__', str(tmp_path/'main.py')), patch.object(main,'build_bot') as build:
        assert main.main([]) == 3
        build.assert_not_called()
