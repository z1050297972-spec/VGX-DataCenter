"""创建预览只列出实际写入的目录。"""

from pathlib import Path

from tests.navwrite.creation_support import creation_api_case, preview_job
from tests.support.nav_manifest import FakeNavigation


def test_creation_preview_omits_format_choices(tmp_path: Path, fake_nav: FakeNavigation) -> None:
    """单目录不再暴露选择格式副本的参数。"""
    with creation_api_case(tmp_path, fake_nav) as (api, dependencies):
        identifier = preview_job(api, dependencies, fake_nav)
        response = api.client.get(f"/api/datasets/creation-previews/{identifier}")
        assert response.status_code == 200
        assert "format_entry_options" not in response.json()
        assert "format_entries" not in response.json()["parameters"]
