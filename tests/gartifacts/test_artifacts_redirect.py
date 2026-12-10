"""The retirement redirect: off by default, soft and hard modes, list and moved tools."""

import inspect
import json
import sqlite3
from pathlib import Path

import pytest

from core.utils import UserInputError
from gartifacts import artifacts_registry, artifacts_tools
from gartifacts.artifacts_config import (
    MOVED_HOSTS_ENV,
    PAGES_REDIRECT_ENV,
    moved_hosts,
    redirect_mode,
)
from gartifacts.artifacts_drive import BundleReport
from gartifacts.artifacts_helpers import (
    Registration,
    format_policy,
    format_registration,
)
from gartifacts.artifacts_policy import ArtifactPolicy, load_policy, policy_version
from gartifacts.artifacts_redirect import (
    MovedLinkError,
    validate_moved_url,
    with_tool_suffix,
    wording,
)
from gartifacts.artifacts_registry import SqliteArtifactRegistry
from tests.gartifacts.fake_drive import FakeDrive
from tests.gartifacts.viewer_helpers import (
    APP,
    OWNER,
    make_bundle as make_viewer_bundle,
)

OTHER = "other@scientist.com"
PAGE = "https://scientistpages.com/p/Ab3dE9"
USER_LINE = "Scientist Artifacts is being replaced by Scientist Pages."


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    monkeypatch.delenv(PAGES_REDIRECT_ENV, raising=False)
    monkeypatch.delenv(MOVED_HOSTS_ENV, raising=False)
    monkeypatch.delenv("WORKSPACE_MCP_ARTIFACTS_CSP_PROFILE", raising=False)


@pytest.fixture
def registry(monkeypatch):
    reg = SqliteArtifactRegistry(":memory:")
    monkeypatch.setattr(artifacts_registry, "_registry", reg)
    return reg


def bundle_in(drive, owner=OWNER):
    folder = drive.bundle(owner=owner)
    drive.add(
        "index.html", folder, mime="text/html", content=b"<h1>hi</h1>", owner=owner
    )
    return folder


register = inspect.unwrap(artifacts_tools.register_artifact)
list_mine = inspect.unwrap(artifacts_tools.list_my_artifacts)
mark = inspect.unwrap(artifacts_tools.mark_artifact_moved)


class TestSettings:
    def test_default_is_off(self):
        assert redirect_mode() == "off"

    @pytest.mark.parametrize("value", ["soft", "HARD", " off "])
    def test_modes(self, monkeypatch, value):
        monkeypatch.setenv(PAGES_REDIRECT_ENV, value)
        assert redirect_mode() == value.strip().lower()

    def test_unknown_value_means_off(self, monkeypatch):
        monkeypatch.setenv(PAGES_REDIRECT_ENV, "maybe")
        assert redirect_mode() == "off"

    def test_moved_hosts(self, monkeypatch):
        assert moved_hosts() == ("scientistpages.com",)
        monkeypatch.setenv(MOVED_HOSTS_ENV, "Pages.example.com, ,scientistpages.com")
        assert moved_hosts() == ("scientistpages.com", "pages.example.com")

    def test_wording_has_every_section(self):
        for name in (
            "tool_suffix",
            "user_line",
            "soft_refusal",
            "hard_refusal",
            "legacy_notice",
            "retirement_notice",
            "steps",
        ):
            assert wording()[name]
        assert USER_LINE in wording()["user_line"]


class TestDescriptions:
    def test_real_tools_are_untouched_when_off(self):
        for fn in (register, artifacts_tools.get_artifact_policy):
            assert "Scientist Pages" not in (inspect.unwrap(fn).__doc__ or "")

    def test_suffix_added_only_in_soft_and_hard(self, monkeypatch):
        def tool():
            """Does a thing."""

        assert with_tool_suffix(tool).__doc__ == "Does a thing."
        for mode in ("soft", "hard"):
            monkeypatch.setenv(PAGES_REDIRECT_ENV, mode)

            def other():
                """Does a thing."""

            assert (
                "use the Scientist Pages connector (create_page) instead"
                in with_tool_suffix(other).__doc__
            )
            assert "search for create_page first" in other.__doc__


class TestRegisterOff:
    @pytest.mark.asyncio
    async def test_same_answer_as_today_and_flag_is_ignored(self, registry):
        drive = FakeDrive()
        folder = bundle_in(drive)
        text = await register(drive, OWNER, folder)
        record = registry.get_by_folder(folder)
        assert record is not None
        assert text.startswith("Registered 'q3 board deck' (1 files, 11 bytes).")
        assert "Scientist" not in text
        assert await register(drive, OWNER, folder, legacy_publish=True) == text
        assert text == format_registration(
            Registration(record, BundleReport(1, 11), None),
            policy_version(ArtifactPolicy()),
        )

    @pytest.mark.asyncio
    async def test_policy_is_exactly_the_policy(self):
        assert await artifacts_tools.get_artifact_policy() == format_policy(
            load_policy()
        )


class TestRegisterSoft:
    @pytest.fixture(autouse=True)
    def soft(self, monkeypatch):
        monkeypatch.setenv(PAGES_REDIRECT_ENV, "soft")

    @pytest.mark.asyncio
    async def test_without_flag_nothing_is_registered(self, registry):
        drive = FakeDrive()
        folder = bundle_in(drive)
        text = await register(drive, OWNER, folder)
        assert registry.get_by_folder(folder) is None
        assert "create_page" in text and "legacy_publish=true" in text
        assert "search for create_page" in text and "being deprecated" in text
        assert "connector settings" in text
        assert "its create_page tool" in text and "/publish-page" not in text
        assert USER_LINE in text

    @pytest.mark.asyncio
    async def test_with_flag_registers_and_adds_notice(self, registry):
        drive = FakeDrive()
        folder = bundle_in(drive)
        text = await register(drive, OWNER, folder, legacy_publish=True)
        assert registry.get_by_folder(folder) is not None
        assert text.startswith("Registered 'q3 board deck'")
        assert "retired in the coming months" in text and USER_LINE in text

    @pytest.mark.asyncio
    async def test_problems_still_raise_with_flag(self, registry):
        with pytest.raises(UserInputError):
            await register(FakeDrive(), OWNER, "missing", legacy_publish=True)

    @pytest.mark.asyncio
    async def test_policy_stays_json_and_carries_the_line(self):
        data = json.loads(await artifacts_tools.get_artifact_policy())
        assert "Scientist Pages" in data["say_to_user"]
        assert "policy_version" in data


class TestRegisterHard:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("flag", [False, True])
    async def test_always_refuses(self, monkeypatch, registry, flag):
        monkeypatch.setenv(PAGES_REDIRECT_ENV, "hard")
        drive = FakeDrive()
        folder = bundle_in(drive)
        text = await register(drive, OWNER, folder, legacy_publish=flag)
        assert registry.get_by_folder(folder) is None
        assert "no longer publishes" in text and USER_LINE in text

    @pytest.mark.asyncio
    async def test_existing_artifacts_are_unaffected(self, monkeypatch, registry):
        record = registry.register("f1", OWNER, "old one")
        monkeypatch.setenv(PAGES_REDIRECT_ENV, "hard")
        assert registry.get_by_hash(record.hash) == record
        assert [r.hash for r in registry.list_by_owner(OWNER)] == [record.hash]


class TestListMine:
    @pytest.mark.asyncio
    async def test_only_the_callers_artifacts(self, registry, monkeypatch):
        monkeypatch.setenv(
            "WORKSPACE_MCP_ARTIFACTS_VIEWER_URL", "https://v.example.com"
        )
        drive = FakeDrive()
        mine = bundle_in(drive)
        theirs = bundle_in(drive, owner=OTHER)
        mine_rec = registry.register(mine, OWNER.upper(), "mine")
        registry.register(theirs, OTHER, "theirs secret")
        text = await list_mine(drive, OWNER)
        assert f"https://v.example.com/a/{mine_rec.hash}-mine/" in text
        assert mine in text and "(present)" in text
        assert "theirs" not in text and theirs not in text
        assert "may be retired in the coming months" in text
        assert "cannot move anything itself" in text
        assert "mark_artifact_moved" in text
        assert USER_LINE not in text  # off

    @pytest.mark.asyncio
    async def test_missing_folder_and_empty_list(self, registry):
        drive = FakeDrive()
        registry.register("gone", OWNER, "ghost")
        assert "(missing)" in await list_mine(drive, OWNER)
        assert "no registered artifacts" in await list_mine(drive, OTHER)

    @pytest.mark.asyncio
    async def test_soft_adds_the_line_and_shows_moved(self, registry, monkeypatch):
        monkeypatch.setenv(PAGES_REDIRECT_ENV, "soft")
        record = registry.register("f1", OWNER, "t")
        registry.set_moved(record.hash, OWNER, PAGE)
        text = await list_mine(FakeDrive(), OWNER)
        assert text.rstrip().endswith(wording()["user_line"])
        assert f"moved to {PAGE}" in text


class TestMarkMoved:
    @pytest.mark.asyncio
    async def test_owner_sets_and_clears(self, registry):
        record = registry.register("f1", OWNER, "t")
        link = f"https://v.example.com/a/{record.hash}-t/"
        assert PAGE in await mark(None, OWNER, link, PAGE)
        assert registry.get_by_hash(record.hash).moved_to == PAGE
        assert "no longer forwards" in await mark(None, OWNER, record.hash, "")
        assert registry.get_by_hash(record.hash).moved_to is None

    @pytest.mark.asyncio
    async def test_only_the_registrant(self, registry):
        record = registry.register("f1", OWNER, "t")
        with pytest.raises(UserInputError, match="No artifact of yours"):
            await mark(None, OTHER, record.hash, PAGE)
        assert registry.get_by_hash(record.hash).moved_to is None

    @pytest.mark.asyncio
    async def test_bad_artifact_and_bad_link(self, registry):
        record = registry.register("f1", OWNER, "t")
        with pytest.raises(UserInputError, match="not an artifact link"):
            await mark(None, OWNER, "nonsense", PAGE)
        with pytest.raises(UserInputError):
            await mark(None, OWNER, record.hash, "http://scientistpages.com/p/Ab3dE9")
        assert registry.get_by_hash(record.hash).moved_to is None

    @pytest.mark.asyncio
    async def test_user_line_in_soft(self, registry, monkeypatch):
        monkeypatch.setenv(PAGES_REDIRECT_ENV, "hard")
        record = registry.register("f1", OWNER, "t")
        assert USER_LINE in await mark(None, OWNER, record.hash, PAGE)


class TestMovedUrl:
    @pytest.mark.parametrize(
        "url",
        [
            PAGE,
            "https://scientistpages.com/p/Ab3dE9/",
            "https://ScientistPages.com/p/Ab3dE9",
            "https://scientistpages.com/p/" + "a_-B" * 5 + "xy",
        ],
    )
    def test_accepts_page_links(self, url):
        assert validate_moved_url(url).startswith("https://scientistpages.com/p/")

    @pytest.mark.parametrize(
        "url",
        [
            "",
            "http://scientistpages.com/p/Ab3dE9",
            "//scientistpages.com/p/Ab3dE9",
            "javascript:alert(1)",
            "https://evil.example.com/p/Ab3dE9",
            "https://scientistpages.com.evil.com/p/Ab3dE9",
            "https://sub.scientistpages.com/p/Ab3dE9",
            "https://user:pw@scientistpages.com/p/Ab3dE9",
            "https://scientistpages.com@evil.com/p/Ab3dE9",
            "https://scientistpages.com:8443/p/Ab3dE9",
            "https://scientistpages.com/p/Ab3dE9?next=x",
            "https://scientistpages.com/p/Ab3dE9#x",
            "https://scientistpages.com/p/Ab3dE9.keykeykey",
            "https://scientistpages.com/p/Ab3dE",
            "https://scientistpages.com/p/Ab3dE9x",
            "https://scientistpages.com/p/Ab3_E9",
            "https://scientistpages.com/p/Ab3dE9/manage",
            "https://scientistpages.com/q/Ab3dE9",
            "https://scientistpages.com/",
            "https://scientistpages.com\\@evil.com/p/Ab3dE9",
            "https://scientistpages.com/p/Ab3dE9\n",
        ],
    )
    def test_refuses_everything_else(self, url):
        with pytest.raises(MovedLinkError):
            validate_moved_url(url)

    def test_extra_host_from_settings(self, monkeypatch):
        url = "https://pages.example.com/p/Ab3dE9"
        with pytest.raises(MovedLinkError):
            validate_moved_url(url)
        monkeypatch.setenv(MOVED_HOSTS_ENV, "pages.example.com")
        assert validate_moved_url(url) == url


class TestRegistry:
    def test_adds_the_column_to_an_old_file(self, tmp_path):
        path = str(tmp_path / "old.sqlite")
        conn = sqlite3.connect(path)
        conn.execute(
            "CREATE TABLE artifacts (hash TEXT PRIMARY KEY, folder_id TEXT NOT NULL "
            "UNIQUE, owner_email TEXT NOT NULL, title TEXT NOT NULL, slug TEXT NOT NULL, "
            "registered_at REAL NOT NULL, last_seen REAL NOT NULL)"
        )
        conn.execute(
            "INSERT INTO artifacts VALUES ('k7f3q9xm','f','a@x.com','T','t',1,1)"
        )
        conn.commit()
        conn.close()
        reg = SqliteArtifactRegistry(path)
        record = reg.get_by_hash("k7f3q9xm")
        assert record is not None and record.moved_to is None
        assert reg.set_moved("k7f3q9xm", "A@x.com", PAGE).moved_to == PAGE
        assert SqliteArtifactRegistry(path).get_by_hash("k7f3q9xm").moved_to == PAGE

    def test_reregistering_keeps_the_forwarding(self):
        reg = SqliteArtifactRegistry(":memory:")
        record = reg.register("f", OWNER, "t")
        reg.set_moved(record.hash, OWNER, PAGE)
        assert reg.register("f", OWNER, "t2").moved_to == PAGE


class TestViewer:
    def test_unmarked_artifact_is_unchanged(self, world):
        _, record = make_viewer_bundle(world)
        response = world.client.get(f"/a/{record.hash}-q3-board-deck/", headers=APP)
        assert response.status_code == 200
        assert "moved" not in response.text.lower()
        assert 'sandbox="allow-scripts allow-modals"' in response.text

    def test_marked_artifact_shows_the_forwarding_page(self, world):
        _, record = make_viewer_bundle(world)
        world.registry.set_moved(record.hash, OWNER, PAGE)
        response = world.client.get(f"/a/{record.hash}-q3-board-deck/", headers=APP)
        text = response.text
        assert response.status_code == 200
        assert "This artifact has moved to Scientist Pages" in text
        assert f'<a href="{PAGE}"' in text
        assert f'http-equiv=refresh content="5;url={PAGE}"' in text
        assert "<iframe" not in text and "/c/" not in text
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"]

    def test_needs_the_gateway_identity_as_before(self, world):
        _, record = make_viewer_bundle(world)
        world.registry.set_moved(record.hash, OWNER, PAGE)
        marker_only = {k: v for k, v in APP.items() if k != "x-test-user"}
        response = world.client.get(
            f"/a/{record.hash}-q3-board-deck/", headers=marker_only
        )
        assert response.status_code == 401
        assert PAGE not in response.text

    def test_owner_can_still_open_the_original(self, world):
        _, record = make_viewer_bundle(world)
        world.registry.set_moved(record.hash, OWNER, PAGE)
        url = f"/a/{record.hash}-q3-board-deck/?original=1"
        assert "<iframe" in world.client.get(url, headers=APP).text
        other = {**APP, "x-test-user": OTHER}
        assert "has moved" in world.client.get(url, headers=other).text

    def test_a_bad_stored_target_is_not_followed(self, world):
        _, record = make_viewer_bundle(world)
        world.registry.set_moved(
            record.hash, OWNER, "https://evil.example.com/p/Ab3dE9"
        )
        response = world.client.get(f"/a/{record.hash}-q3-board-deck/", headers=APP)
        assert "evil.example.com" not in response.text
        assert "<iframe" in response.text


class TestMigrationSteps:
    def test_last_step_tells_the_user_to_trash_and_the_model_not_to(self):
        last = wording()["steps"].splitlines()[-1]
        assert last.startswith("6. ")
        assert "do not delete or trash anything yourself" in last
        assert "update_page" in last and "recoverable" in last
        assert "expires unless an owner renews it" in last

    def test_no_tool_in_the_package_deletes_or_trashes_drive_files(self):
        forbidden = (".delete(", "trashed=True", '"trashed": True', "'trashed': True")
        package = Path(artifacts_tools.__file__).parent
        for path in package.glob("*.py"):
            text = path.read_text(encoding="utf-8")
            for token in forbidden:
                assert token not in text, f"{path.name} contains {token}"
