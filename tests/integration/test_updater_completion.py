"""Exercise the updater's Qt transitions without downloading or launching anything."""

import base64
import hashlib
import json
import logging
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from PyQt5.QtGui import QFont
from PyQt5.QtWidgets import QLabel


INSTALLER = Path(__file__).resolve().parents[2] / "installer"


@pytest.fixture
def updater(qtbot, monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(INSTALLER / "src"))
    monkeypatch.chdir(INSTALLER)
    import app_presenter as app
    from utils import update_policy

    monkeypatch.setattr(update_policy, "CACHE", tmp_path / "required-update.json")

    monitor = SimpleNamespace(width=1280, height=720)
    monkeypatch.setattr("main_view.get_monitors", lambda: [monitor])
    monkeypatch.setattr(
        "visual.fonts.fonts", {name: QFont() for name in ("light", "regular", "bold")}
    )
    view = app.MainView()
    qtbot.addWidget(view)

    config = tmp_path / "config.yml"
    config.write_text("owner: example\nrepo: releases\n", encoding="utf-8")
    releases = []

    assets = {}

    def respond(request):
        if request.url.path.endswith("/releases"):
            return httpx.Response(200, json=releases)
        return httpx.Response(200, content=assets[request.url.path])

    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(httpx, "Client", partial(httpx.Client, transport=transport))

    downloader = app.UpdateDownloaderService()
    downloader.start_download = Mock()
    verifier = app.SignatureVerifyService()
    verifier.start_verification = Mock()
    installer = app.InstallerService()
    installer.start_installation = Mock()
    batch = app.BatchExecutorService("apply_update.bat")
    batch.execute = Mock()
    popen = Mock()
    monkeypatch.setattr(app.subprocess, "Popen", popen)
    monkeypatch.setattr(app, "QApplication", Mock())
    presenter = app.AppPresenter(
        view,
        app.ConfigLoadService(str(config)),
        app.VersionRetrieveService(str(tmp_path)),
        app.UpdateCheckerService(),
        downloader,
        verifier,
        installer,
        batch,
    )
    presenter._main_exe_path = str(tmp_path / "main.exe")
    presenter._installer_path = str(tmp_path / "velide_installer.exe")
    return SimpleNamespace(
        presenter=presenter,
        view=view,
        releases=releases,
        downloader=downloader,
        verifier=verifier,
        installer=installer,
        batch=batch,
        popen=popen,
        assets=assets,
        config=config,
    )


def check_completion(updater, qtbot, expected):
    screen = updater.view.finished_screen
    assert updater.view.stack.currentWidget() is screen
    assert "\n".join(label.text() for label in screen.findChildren(QLabel)) == expected
    updater.popen.assert_not_called()
    assert screen._timer.isActive() and screen._timer.interval() == 2000
    with qtbot.waitSignal(screen.quit_app):
        screen._timer.setInterval(1)


@pytest.mark.parametrize(
    "releases",
    [
        [{"tag_name": "v4.3.0"}],
        [],
        [{"tag_name": "v4.4.0-rc1", "prerelease": True}],
    ],
    ids=["already-current", "empty", "prereleases-only"],
)
def test_no_update_opens_velide(updater, qtbot, tmp_path, releases):
    (tmp_path / "version.txt").write_text("4.3.0", encoding="utf-8")
    updater.releases.extend(releases)
    with qtbot.waitSignal(updater.presenter.finished_state.entered):
        updater.presenter.run()

    assert "última versão" not in updater.view.update_screen.update_label.text()
    check_completion(
        updater, qtbot, "Nenhuma atualização disponível.\nAbrindo o Velide…"
    )
    updater.downloader.start_download.assert_not_called()
    updater.batch.execute.assert_not_called()
    updater.popen.assert_called_once()
    executable, flag = updater.popen.call_args.args[0]
    assert Path(executable).name == "main.exe" and flag == "--is-update-checked"


def test_unknown_version_is_not_reported_as_zero_or_corrupt(updater, qtbot, caplog):
    caplog.set_level(logging.INFO)
    with qtbot.waitSignal(updater.presenter.finished_state.entered):
        updater.presenter.run()

    check_completion(
        updater,
        qtbot,
        "Não foi possível identificar a versão instalada.\n"
        "Nenhuma atualização disponível.\nAbrindo o Velide…",
    )
    updater.popen.assert_called_once()
    assert "0.0.0" not in caplog.text
    assert "corrompida" not in caplog.text


def release(updater, monkeypatch, minimum=None):
    from cryptography.hazmat.primitives.asymmetric import rsa, padding
    from cryptography.hazmat.primitives import hashes
    from utils import update_policy

    key = rsa.generate_private_key(65537, 2048)
    monkeypatch.setattr(update_policy, "load_public_key", lambda _: key.public_key())
    assets = [
        "velide_install_x64.exe",
        "velide_install_x86.exe",
        "manifest.json",
        "manifest.sig",
    ]
    data = dict(manifest_version="1.0", hash_algorithm="sha256", release_version="4.4.0",
                files=[dict(filename=f, hash=hashlib.sha256(b"installer").hexdigest()) for f in assets[:2]])
    if minimum:
        data["minimum_version"] = minimum
    raw = json.dumps(data).encode()
    updater.assets["/manifest.json"] = raw
    updater.assets["/manifest.sig"] = base64.b64encode(key.sign(
        hashlib.sha256(raw).digest(), padding.PSS(
            mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.MAX_LENGTH
        ), hashes.SHA256()))
    updater.releases.append(
        {
            "tag_name": "v4.4.0",
            "assets": [
                {"name": name, "browser_download_url": f"https://example.org/{name}"}
                for name in assets
            ],
        }
    )


def test_batch_launch_reports_progress_and_leaves_restart_to_script(updater, qtbot, monkeypatch):
    # A missing local version must still allow the check to find an update.
    release(updater, monkeypatch)
    with qtbot.waitSignal(updater.presenter.downloading_state.entered):
        updater.presenter.run()
    updater.downloader.start_download.assert_called_once()
    updater.downloader.finished.emit()
    updater.verifier.start_verification.assert_called_once()
    updater.verifier.verification_finished.emit()
    updater.installer.start_installation.assert_called_once()
    updater.installer.finished.emit()
    updater.batch.execute.assert_called_once()
    assert updater.view.stack.currentWidget() is updater.view.update_screen
    assert not updater.view.finished_screen._timer.isActive()

    with qtbot.waitSignal(updater.presenter.finished_state.entered):
        updater.batch.launched.emit()
    check_completion(updater, qtbot, "Atualizando o Velide para a versão 4.4.0…")
    updater.popen.assert_not_called()


def test_config_retry_and_optional_release_can_be_deferred(updater, qtbot, monkeypatch):
    Path(updater.presenter._main_exe_path).touch()
    updater.config.write_text("not: [valid")
    release(updater, monkeypatch)
    with qtbot.waitSignal(updater.presenter.error_state.entered):
        updater.presenter.run()
    assert "configurações" in updater.view.error_screen.error_description.text()
    updater.config.write_text("owner: example\nrepo: releases\n")
    updater.view.error_screen.button.click()
    qtbot.waitUntil(updater.view.update_screen.defer.isVisible)
    updater.popen.assert_not_called()
    updater.view.update_screen.defer.click()
    updater.popen.assert_called_once()
    assert updater.popen.call_args.args[0][-1] == "--is-update-checked"
    assert not updater.presenter._delay.isActive()
    updater.downloader.start_download.assert_not_called()


def test_required_version_survives_download_failure_retry_and_offline_restart(updater, qtbot, monkeypatch):
    from utils.update_policy import required_version

    Path(updater.presenter._main_exe_path).touch()
    release(updater, monkeypatch, minimum="4.4.0")
    with qtbot.waitSignal(updater.presenter.downloading_state.entered):
        updater.presenter.run()
    assert str(required_version()) == "4.4.0"
    assert updater.view.update_screen.defer.isHidden()
    updater.downloader.progress.emit(12, 0)
    with qtbot.waitSignal(updater.presenter.error_state.entered):
        updater.downloader.error.emit("HTTP failure", "trace")
    assert updater.view.error_screen.open_installed.isHidden()
    assert "obrigatória" in updater.view.error_screen.error_description.text()
    updater.view.error_screen.skip.emit()
    updater.popen.assert_not_called()
    updater.releases.clear()
    with qtbot.waitSignal(updater.presenter.error_state.entered):
        updater.view.error_screen.button.click()
    assert updater.view.error_screen.open_installed.isHidden()
    updater.popen.assert_not_called()


@pytest.mark.parametrize("tamper", ["manifest", "exe"])
def test_never_install_unverified_update(updater, qtbot, monkeypatch, tamper):
    release(updater, monkeypatch, minimum="4.4.0")
    if tamper == "manifest":
        updater.assets["/manifest.json"] += b" "
        with qtbot.waitSignal(updater.presenter.error_state.entered):
            updater.presenter.run()
        updater.downloader.start_download.assert_not_called()
    else:
        del updater.verifier.start_verification
        Path(updater.presenter._installer_path).write_bytes(b"bad")
        with qtbot.waitSignal(updater.presenter.downloading_state.entered):
            updater.presenter.run()
        with qtbot.waitSignal(updater.presenter.error_state.entered):
            updater.downloader.finished.emit()
    assert "autenticidade" in updater.view.error_screen.error_description.text()
    updater.installer.start_installation.assert_not_called()


def test_offline_opens_installed_version_once(updater, qtbot, monkeypatch):
    def offline(*args, **kwargs):
        raise httpx.ConnectError("offline")
    monkeypatch.setattr(httpx, "Client", offline)
    Path(updater.presenter._main_exe_path).touch()
    with qtbot.waitSignal(updater.presenter.error_state.entered):
        updater.presenter.run()
    assert updater.presenter._fallback.isActive()
    updater.view.error_screen.open_installed.click()
    assert not updater.presenter._fallback.isActive()
    updater.popen.assert_called_once()
    updater.installer.start_installation.assert_not_called()


def test_verified_optional_installer_failure_allows_open(updater, qtbot, monkeypatch):
    release(updater, monkeypatch)
    del updater.verifier.start_verification
    Path(updater.presenter._installer_path).write_bytes(b"installer")
    with qtbot.waitSignal(updater.presenter.downloading_state.entered):
        updater.presenter.run()
    Path(updater.presenter._main_exe_path).touch()
    updater.downloader.finished.emit()
    qtbot.waitUntil(lambda: updater.installer.start_installation.called)
    with qtbot.waitSignal(updater.presenter.error_state.entered):
        updater.installer.error.emit("exit code 5 / internal path")
    assert "instalar" in updater.view.error_screen.error_description.text()
    assert "internal" not in updater.view.error_screen.error_description.text()
    assert updater.view.error_screen.open_installed.isVisible()
    updater.presenter._fallback.start(1)
    qtbot.waitUntil(lambda: updater.popen.called)
    updater.popen.assert_called_once()
