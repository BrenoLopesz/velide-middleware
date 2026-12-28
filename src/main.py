import argparse
import logging
import os
import subprocess
import sys
import traceback

from PyQt5.QtGui import QIcon
from PyQt5.QtWidgets import QApplication
from PyQt5.QtCore import QThreadPool
from sqlalchemy import create_engine

from config import Settings, TargetSystem, config, config_path, install_effective_settings
from connectors.farmax.farmax_repository import FarmaxRepository
from connectors.farmax.farmax_setup import FarmaxSetup
from models.app_context_model import Services
from repositories.deliveries_repository import DeliveryRepository
from services.deliveries_service import DeliveriesService
from services.deliverymen_retriever_service import DeliverymenRetrieverService
from services.reconciliation_service import ReconciliationService
from services.sqlite_service import SQLiteService
from services.strategies.cds_strategy import CdsStrategy
from services.auth_service import AuthService
from services.strategies.connectable_strategy import IConnectableStrategy
from services.strategies.farmax_strategy import FarmaxStrategy
from services.tracking_persistence_service import TrackingPersistenceService
from services.velide_action_handler import VelideActionHandler
from services.velide_websockets_service import VelideWebsocketsService
from api.velide_gateway import VelideGateway
from utils.sql_utils import get_farmax_engine_string
from utils.tray_guard import TrayGuard
from utils.tray_manager import AppTrayIcon
from visual.main_view import MainView
from utils.log_handler import PackageFilter, QLogHandler
from utils.logger import setup_logging
from utils.bundle_dir import APP_ICON_PATH, BUNDLE_DIR
from utils.fix_asyncio import apply_asyncio_fix
from utils import instance_lock
from utils.instance_activation import listen_for_reopen, request_reopen
from visual.fonts import load_fonts

# --- Startup Helpers ---


def loadCSS() -> str:
    """Loads the main stylesheet."""
    css_path = os.path.join(BUNDLE_DIR, "resources", "style.css")
    with open(css_path, "r") as f:
        return f.read()


def is_update_checked() -> bool:
    """Parses command-line arguments to check if update has been run."""
    parser = argparse.ArgumentParser(
        description="Middleware to connect various different softwares to Velide."
    )
    parser.add_argument(
        "--is-update-checked",
        action="store_true",
        help="If update wasn't checked, it will close and run " \
        "the update auto-installer first instead.",
    )
    args = parser.parse_args()
    return bool(args.is_update_checked)


def open_installer(installer_path: str):
    """Launches the installer executable in a detached process."""
    creation_flags = 0
    if sys.platform == "win32":
        creation_flags = subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS

    subprocess.Popen(
        [installer_path],
        creationflags=creation_flags,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
    )


def handle_startup_error(e: Exception):
    """Displays a fatal error to the user before exiting."""
    logging.getLogger(__name__).critical("FATAL: Application failed to start.", exc_info=e)
    print("--- APPLICATION FAILED TO START ---")
    print(f"ERROR: {e}")
    traceback.print_exc()
    input("Press Enter to exit...")


# --- Application Setup Functions ---


def perform_pre_boot_checks():
    """Handles tasks that must run before QApplication is initialized."""
    apply_asyncio_fix()
    instance_lock.acquire_lock(on_busy=request_reopen)


def handle_updates() -> bool:
    """
    Checks if an update is required and runs the installer.
    Returns True if the application should exit, False otherwise.
    """
    if not is_update_checked() and getattr(sys, "frozen", False):
        installer_path = os.path.join(BUNDLE_DIR, "installer", "main.exe")
        open_installer(installer_path)
        return True  # Signal to exit
    return False  # Signal to continue


def create_application() -> QApplication:
    """Initializes and configures the QApplication."""
    app = QApplication(sys.argv)
    app.setWindowIcon(QIcon(APP_ICON_PATH))
    app.setStyleSheet(loadCSS())
    load_fonts()
    return app


def configure_logging(view: MainView):
    """Sets up logging and connects the handler to the main view."""
    log_handler = QLogHandler(parent=view)
    view.dashboard_log = log_handler
    filters = [
        "httpx",
        "httpcore",
        "urllib3",
        "requests",
        "pydantic",
        "watchdog",
        "PyYAML",
        "gql",
        "websockets",
    ]
    # Explicitly silence noisy libraries. 
    # This prevents them from bubbling up INFO logs to your handlers.
    logging.getLogger("gql").setLevel(logging.WARNING)
    logging.getLogger("websockets").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    src_filter = PackageFilter(filters)
    log_handler.addFilter(src_filter)
    log_handler.new_log.connect(view.dashboard_screen.log_table.add_row)
    setup_logging(log_handler)  # Assuming this configures the root logger

def setup_tray_icon(
        app: QApplication,
        main_view: MainView,
        services: Services
):
    def show_window_func():
        main_view.showNormal()
        main_view.activateWindow()

    def quit_app_func():
        # Ensure cleanup happens before quitting
        tray.cleanup()
        services.websockets.stop_service()
        app.quit()
        QThreadPool.globalInstance().waitForDone(1000)
        os._exit(0)

    tray = AppTrayIcon(
        icon_path=APP_ICON_PATH,
        parent=main_view,
        callback_open_ui=show_window_func,
        callback_close_app=quit_app_func,
        tooltip="Middleware para conectar um ERP ao Velide."
    )
    main_view.set_tray_icon(tray)

    TrayGuard.register(tray)
    app.aboutToQuit.connect(tray.cleanup)

def create_strategy(
    app_config: Settings,
    tracking_persistence_service: TrackingPersistenceService,
    websockets_service: VelideWebsocketsService,
    reconciliation_service: ReconciliationService,
    deliverymen_retriever: DeliverymenRetrieverService,
) -> IConnectableStrategy:
    """Factory function to create the correct delivery strategy."""
    if app_config.target_system == TargetSystem.CDS:
        # GUARD CLAUSE: Ensure the specific config for this strategy exists
        if not app_config.folder_to_watch:
            raise ValueError(
                "Configuração inválida: 'folder_to_watch' " \
                "é obrigatório para o sistema CDS."
            )

        return CdsStrategy(app_config.api, app_config.folder_to_watch, tracking_persistence_service.journal,
                           baseline_path=getattr(tracking_persistence_service.journal, "cds_baseline_path", None))

    elif app_config.target_system == TargetSystem.FARMAX:
        if not app_config.farmax:
            raise ValueError(
                "Configuração inválida: 'farmax' é obrigatório para o sistema Farmax."
            )

        # sqlite_manager = SQLiteManager(app_config.sqlite_path)
        engine = create_engine(
            get_farmax_engine_string(app_config.farmax),
            pool_size=3,
            max_overflow=5,
            pool_pre_ping=True,
        )
        farmax_setup = FarmaxSetup(engine)
        capabilities = farmax_setup.initial_setup()
        farmax_repository = FarmaxRepository(
            engine, journal=tracking_persistence_service.journal.journal,
            log_available=capabilities["log_available"],
            capture_verified=capabilities["capture_matches_retained"],
        )
        return FarmaxStrategy(
            farmax_config=app_config.farmax,
            # farmax_setup=farmax_setup,
            farmax_repository=farmax_repository,
            persistence_service=tracking_persistence_service,
            websockets_service=websockets_service,
            reconciliation_service=reconciliation_service,
            deliverymen_retriever=deliverymen_retriever,
        )

    # Handles missing strategy
    raise ValueError(f"Sistema alvo não suportado: {app_config.target_system}")


def build_services(app_config: Settings, upgrade=None, ownership=None) -> Services:
    """Creates and wires together all core application services."""
    if app_config.onboarding:
        raise ValueError("Conclua a configuração do Velide antes de iniciar a sincronização")
    if (app_config.target_system == TargetSystem.CDS and not app_config.api.native
            and (app_config.reconciliation.merchant_id or app_config.reconciliation.branch_id)):
        # The scoped history journal requires a transactional ERP receipt
        # connector. CDS uses the native order-state projection instead.
        raise ValueError("O CDS não aceita a recuperação por histórico do Farmax. "
                         "Use a integração nativa do CDS ou revise a configuração de reconciliação.")
    if app_config.target_system == TargetSystem.FARMAX and app_config.farmax and not app_config.api.source_timezone:
        app_config.api.source_timezone = app_config.farmax.timezone
    velide_gateway = VelideGateway(
        app_config.api,
        app_config.target_system,
        app_config.reconciliation,
    )
    velide_gateway.ownership = ownership
    auth_service = AuthService(app_config.auth, velide_gateway, token_path=app_config.token_path)
    delivery_repository = DeliveryRepository()
    from services.sync_journal_service import SyncJournalService
    db_path = os.path.join(BUNDLE_DIR, app_config.sqlite_path)
    scope = app_config.api.velide_server + "|" + app_config.target_system.value
    if app_config.api.native:
        scope += "|" + app_config.api.native.merchant_id + "|" + app_config.api.native.connection_id
    from utils.source_identity import configured_source_identity
    journal = SyncJournalService(db_path, scope, configured_source_identity(app_config),
                                 app_config.api.native.timezone if app_config.api.native else app_config.api.source_timezone,
                                 ownership)
    if app_config.farmax:
        journal.journal.checkout_warning_minutes = app_config.farmax.checkout_warning_minutes
    if upgrade:
        journal.cds_baseline_path = upgrade.cds_baseline_path
        if app_config.target_system == TargetSystem.FARMAX:
            journal.journal.prepare_farmax_intake()
    deliveries_service = DeliveriesService(
        gateway=velide_gateway,
        api_config=app_config.api,
        target_system=app_config.target_system,
        delivery_repository=delivery_repository,
        journal=journal,
    )
    sqlite_service = SQLiteService(os.path.join(BUNDLE_DIR, app_config.sqlite_path))
    tracking_persistance_service = TrackingPersistenceService(
        sqlite_service,
        app_config.sqlite_days_retention,
        journal=journal,
    )
    auth_service.session_invalidated.connect(deliveries_service._dispatcher.invalidate_auth)
    if ownership is not None and app_config.target_system == TargetSystem.FARMAX:
        deliveries_service.delivery_acknowledged.connect(
            lambda internal, order: tracking_persistance_service.reserve_id(internal))
    if app_config.api.native:
        from services.native_reconciliation_service import NativeReconciliationService
        reconciliation_service = NativeReconciliationService(velide_gateway, journal, app_config.target_system)
        deliveries_service.set_recovery_service(reconciliation_service)
        reconciliation_service.order_restored.connect(deliveries_service._on_order_restored)
        reconciliation_service.order_state.connect(deliveries_service.on_native_state)
    else:
        reconciliation_service = ReconciliationService(
            gateway=velide_gateway,
            tracking_service=tracking_persistance_service,
            api_config=app_config.api,
            target_system=app_config.target_system,
            reconciliation_config=app_config.reconciliation,
        )
        if reconciliation_service.store:
            deliveries_service._dispatcher.import_staged.connect(
                lambda _: reconciliation_service.trigger_reconciliation()
            )
    velide_action_handler = VelideActionHandler(
        delivery_repository,
        legacy_actions=not app_config.api.native and velide_gateway.recovery_store is None,
    )
    native_farmax = app_config.api.native and app_config.target_system == TargetSystem.FARMAX
    websockets_service = VelideWebsocketsService(app_config.api, auth_service, journal.journal if native_farmax else None)
    if native_farmax:
        from services.native_change_feed_service import NativeChangeFeedService
        reconciliation_service.change_feed = NativeChangeFeedService(velide_gateway, journal, reconciliation_service)
        reconciliation_service.change_feed.progressed.connect(reconciliation_service.check_recovery)
        reconciliation_service.change_feed.freshness.connect(reconciliation_service.feed_freshness)
        websockets_service.refresh_requested.connect(reconciliation_service.change_feed.trigger)
    if app_config.api.native:
        if not native_farmax:
            websockets_service.refresh_requested.connect(reconciliation_service.trigger_reconciliation)
            websockets_service.job_changed.connect(reconciliation_service.job_changed)
        deliveries_service._dispatcher.mutation_changed.connect(reconciliation_service.invalidate_pending_reads)
        if app_config.target_system == TargetSystem.CDS and ownership is None:
            deliveries_service.listening_started.connect(reconciliation_service.start_service)
            deliveries_service.listening_started.connect(websockets_service.start_service)
    if ownership is not None and app_config.target_system == TargetSystem.CDS:
        deliveries_service._dispatcher.scope_ready.connect(reconciliation_service.start_service)
        deliveries_service._dispatcher.scope_ready.connect(websockets_service.start_service)
        deliveries_service._dispatcher.scope_invalidated.connect(reconciliation_service.stop_service if hasattr(reconciliation_service, "stop_service") else reconciliation_service.timer.stop)
        deliveries_service._dispatcher.scope_invalidated.connect(websockets_service.stop_service)
    deliverymen_retriever_service = DeliverymenRetrieverService(
        velide_gateway,
        app_config.api, 
        app_config.target_system
    )
    sqlite_service.add_many_mappings_result.connect(lambda _: sqlite_service.request_get_all_mappings())
    sqlite_service.all_mappings_found.connect(deliverymen_retriever_service.update_mapping_cache)

    return Services(
        auth=auth_service,
        deliveries=deliveries_service,
        sqlite=sqlite_service,
        tracking_persistence=tracking_persistance_service,
        deliverymen_retriever=deliverymen_retriever_service,
        websockets=websockets_service,
        delivery_repository=delivery_repository,
        velide_action_handler=velide_action_handler,
        reconciliation=reconciliation_service,
    )

def setup_strategy(
        app_config: Settings, 
        services: Services
    ) -> IConnectableStrategy:
    strategy = create_strategy(
        app_config,
        services.tracking_persistence,
        services.websockets,
        services.reconciliation,
        services.deliverymen_retriever,
    )

    services.deliveries.set_strategy(strategy)
    services.deliverymen_retriever.set_strategy(strategy)

    return strategy

# --- Main Execution ---

@TrayGuard.cleanup_on_error
def main():
    """Main application entry point."""

    # Run checks before any GUI code
    perform_pre_boot_checks()

    # Handle updates and exit if necessary
    if handle_updates():
        sys.exit(0)


    # Create the Qt Application and main view

    app = create_application()
    view = MainView()


    # Set up logging
    configure_logging(view)

    if config.onboarding:
        from visual.screens.native_onboarding_screen import NativeOnboardingDialog
        setup = NativeOnboardingDialog(config_path, BUNDLE_DIR)
        if setup.exec_() != setup.Accepted:
            return
        install_effective_settings(config, Settings.from_yaml(config_path))

    # Keep the installed source/configuration while adopting old local storage.
    # A centrally provisioned native package is applied atomically, when present.
    from local_upgrade import upgrade_installation
    upgrade = upgrade_installation(config_path, BUNDLE_DIR)
    install_effective_settings(config, upgrade.settings)
    upgrade.report_instructions(logging.getLogger(__name__))

    # Each profile owns its auth, services and ERP obligations. The selector
    # changes new intake only; the other profile remains available for recovery.
    from services.profile_application import ProfileApplication
    runtime = ProfileApplication(app, config, upgrade, config_path, BUNDLE_DIR, view)
    # Keep retired Qt receivers alive after their drained shutdown; a queued
    # presentation-only signal must never target a destroyed object.
    retired = []
    from services.rollout_controller import RolloutController
    def attach(current):
        current.rollout = RolloutController(current, config_path, BUNDLE_DIR)
        current.rollout.activated.connect(rebuild)
    def rebuild(_result):
        nonlocal runtime
        old = runtime
        old.shutdown()
        for profile in old.runtimes.values():
            profile.presenter._machine.stop()
            profile.view.hide()
        retired.append(old)
        effective = upgrade_installation(config_path, BUNDLE_DIR)
        install_effective_settings(config, effective.settings)
        replacement_view = MainView()
        configure_logging(replacement_view)
        runtime = ProfileApplication(app, config, effective, config_path, BUNDLE_DIR, replacement_view)
        attach(runtime)
        runtime.start()
    attach(runtime)
    # Resolve the current runtime after a live handoff, not the retired tray.
    listen_for_reopen(app, instance_lock.LOCK_FILE_PATH, lambda: runtime.show_selected())
    runtime.start()

    # Run the application event loop
    result = app.exec_()
    # A system quit can bypass the tray retry timer. Keep Qt senders alive
    # while a slow, already-started ERP call finishes posting its result.
    runtime.finish_exit()
    sys.exit(result)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        handle_startup_error(e)
