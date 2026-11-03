import pytest

from app import auth_setup


def test_terminal_session_management_points_to_bot_commands():
    with pytest.raises(SystemExit, match="Use /login or /logout in a private chat"):
        auth_setup.main()