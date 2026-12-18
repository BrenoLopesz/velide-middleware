"""Exercise the updater's Qt transitions without downloading or launching anything."""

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

    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=releases))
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
    return SimpleNamespace(
        presenter=presenter,
        view=view,
        releases=releases,
        downloader=downloader,
        verifier=verifier,
        installer=installer,
        batch=batch,
        popen=popen,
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


def test_batch_launch_reports_progress_and_leaves_restart_to_script(updater, qtbot):
    # A missing local version must still allow the check to find an update.
    assets = [
        "velide_install_x64.exe",
        "velide_install_x86.exe",
        "manifest.json",
        "manifest.sig",
    ]
    updater.releases.append(
        {
            "tag_name": "v4.4.0",
            "assets": [
                {"name": name, "browser_download_url": f"https://example.org/{name}"}
                for name in assets
            ],
        }
    )
    with qtbot.waitSignal(updater.presenter.downloading_state.entered):
        updater.presenter.run()
    updater.downloader.start_download.assert_called_once()
    updater.downloader.finished.emit()
    updater.verifier.start_verification.assert_called_once()
    updater.verifier.verification_finished.emit([{"valid": True}])
    updater.installer.start_installation.assert_called_once()
    updater.installer.finished.emit()
    updater.batch.execute.assert_called_once()
    assert updater.view.stack.currentWidget() is updater.view.update_screen
    assert not updater.view.finished_screen._timer.isActive()

    with qtbot.waitSignal(updater.presenter.finished_state.entered):
        updater.batch.launched.emit()
    check_completion(updater, qtbot, "Atualizando o Velide para a versão 4.4.0…")
    updater.popen.assert_not_called()
