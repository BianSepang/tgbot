"""Google Drive rendering/credential-classification tests (``utils.gdrive_client``).

Network-facing Drive calls (resumable uploads, token refresh, listing) need
live credentials and are out of scope; the pure text/keyboard rendering and
credential-payload classification that feed them are pinned here.
"""

import pytest

from utils.gdrive_client import (
    DriveListItem,
    _is_authorized_user_credentials,
    _is_service_account_credentials,
    _require_string_field,
    build_gdlist_keyboard,
    build_gdlist_text,
)

_FOLDER_MIME = "application/vnd.google-apps.folder"


def make_item(
    name: str,
    *,
    mime: str = "text/plain",
    size: str = "",
    link: str = "https://drive.example.com/x",
) -> DriveListItem:
    """Builds a ``DriveListItem`` with the given display fields."""
    return DriveListItem(
        id=name, name=name, mimeType=mime, size=size, webViewLink=link
    )


class TestBuildGdlistText:
    def test_header_without_search(self) -> None:
        text = build_gdlist_text([], page_num=2, search=None)
        assert text.startswith("📂 **Page 2**")

    def test_header_with_search(self) -> None:
        text = build_gdlist_text([], page_num=1, search="report")
        assert 'Search: "report"' in text

    def test_file_entry_with_link_and_size(self) -> None:
        text = build_gdlist_text(
            [make_item("report.pdf", size="2048")], page_num=1, search=None
        )
        assert "1. 📄 [report.pdf](https://drive.example.com/x) (2.0 KB)" in text

    def test_folder_entry_hides_size(self) -> None:
        text = build_gdlist_text(
            [make_item("pics", mime=_FOLDER_MIME, size="9999")], page_num=1, search=None
        )
        assert "📁 [pics]" in text
        assert "KB" not in text

    def test_missing_link_uses_backticks_and_bad_size_ignored(self) -> None:
        text = build_gdlist_text(
            [make_item("plain.bin", size="not-a-number", link="")],
            page_num=1,
            search=None,
        )
        assert "1. 📄 `plain.bin`" in text
        assert "(" not in text.splitlines()[-1]


class TestBuildGdlistKeyboard:
    def test_none_without_navigation(self) -> None:
        assert build_gdlist_keyboard("abcd1234", None, has_prev=False) is None

    def test_next_only(self) -> None:
        markup = build_gdlist_keyboard("abcd1234", "tok-next", has_prev=False)
        assert markup is not None
        buttons = markup.inline_keyboard[0]
        assert len(buttons) == 1
        assert buttons[0].callback_data == "gdlist:next:abcd1234:tok-next"

    def test_prev_only_with_empty_token_fallback(self) -> None:
        markup = build_gdlist_keyboard("abcd1234", None, has_prev=True)
        assert markup is not None
        buttons = markup.inline_keyboard[0]
        assert buttons[0].callback_data == "gdlist:prev:abcd1234:"

    def test_both_buttons_fit_callback_limit(self) -> None:
        markup = build_gdlist_keyboard(
            "abcd1234", "tok-next", has_prev=True, prev_token="tok-prev"
        )
        assert markup is not None
        buttons = markup.inline_keyboard[0]
        assert [b.callback_data for b in buttons] == [
            "gdlist:prev:abcd1234:tok-prev",
            "gdlist:next:abcd1234:tok-next",
        ]
        assert all(len(str(b.callback_data)) <= 64 for b in buttons)


class TestRequireStringField:
    def test_returns_value(self) -> None:
        assert _require_string_field({"client_id": "abc"}, "client_id", "Cfg") == "abc"

    @pytest.mark.parametrize("data", [{}, {"client_id": ""}, {"client_id": 42}, {"x": "y"}])
    def test_missing_or_invalid_raises(self, data: dict[str, object]) -> None:
        with pytest.raises(RuntimeError, match="client_id"):
            _require_string_field(data, "client_id", "Cfg")


class TestCredentialClassification:
    def test_service_account_by_type(self) -> None:
        assert _is_service_account_credentials({"type": "service_account"}) is True

    def test_service_account_by_key_fields(self) -> None:
        data: dict[str, object] = {"private_key": "-----BEGIN", "client_email": "x@y.z"}
        assert _is_service_account_credentials(data) is True

    def test_not_service_account(self) -> None:
        assert _is_service_account_credentials({"type": "authorized_user"}) is False
        assert _is_service_account_credentials({}) is False

    def test_authorized_user_by_type(self) -> None:
        assert _is_authorized_user_credentials({"type": "authorized_user"}) is True

    def test_authorized_user_by_fields(self) -> None:
        data: dict[str, object] = {"refresh_token": "r", "client_id": "id", "client_secret": "s"}
        assert _is_authorized_user_credentials(data) is True

    def test_authorized_user_requires_all_fields(self) -> None:
        assert _is_authorized_user_credentials({"refresh_token": "r"}) is False
        assert _is_authorized_user_credentials({}) is False
