import logging
from types import SimpleNamespace

from PyQt5.QtCore import QObject

from connectors.farmax.identity import courier_key


def choices(couriers):
    """Use the stable Farmax code even when two active names match."""
    options = {}
    for item in couriers:
        branch = getattr(item, "shared_branch", None)
        label = f"{item.name} · {item.id}" + (f" · Filial {branch}" if branch else "")
        options[label] = item.id
    return options


def validate_links(selected, saved, remote, local):
    if remote is None or local is None:
        raise ValueError("Aguardando as listas de entregadores do Velide e do Farmax.")
    if not selected:
        raise ValueError("Nenhum entregador selecionado.")
    available = choices(local)
    active = {item.id for item in remote}
    if len(active) != len(remote) or len({item.id for item in local}) != len(local):
        raise ValueError("Cadastro duplicado. Confira as listas de entregadores.")
    links = {}
    for courier, label in selected.items():
        if courier not in active or label not in available:
            raise ValueError("A seleção mudou. Reabra os vínculos e confira os entregadores.")
        links[courier] = available[label]
    # Include invisible/inactive couriers in the uniqueness check, and allow
    # explicit swaps. A blank selection never removes an existing link.
    final = {key: courier_key(value) for key, value in dict(saved, **links).items()}
    if len(set(final.values())) != len(final):
        for label in selected.values():
            if list(final.values()).count(available[label]) > 1:
                raise ValueError(f"{label} já tem outro vínculo. Escolha um entregador diferente em cada linha.")
        raise ValueError("Há vínculos duplicados. Peça ao suporte para conferir os cadastros.")
    return links


class DeliverymenMappingPresenter(QObject):
    def __init__(self, view, services, machine):
        super().__init__()
        self.logger = logging.getLogger(__name__)
        self.screen = view.deliverymen_mapping_screen
        self.db = services.sqlite
        self.retriever = services.deliverymen_retriever
        self.workflow = workflow = machine.logged_in_state.deliverymen_mapping_workflow
        self.pending = None
        workflow.check_mapping_state.entered.connect(self.retriever.check_if_mapping_is_required)
        workflow.gathering_deliverymen_state.entered.connect(self.retriever.fetch_deliverymen)
        workflow.retrieving_mappings_state.entered.connect(self.db.request_get_all_mappings)
        workflow.comparing_mappings_state.entered.connect(self._compare)
        workflow.deliverymen_mapping_state.entered.connect(self.on_deliverymen_received)
        workflow.mapping_stored_state.entered.connect(self.on_mapping_success)
        self.screen.save_config.connect(self.validate_mapping)
        self.screen.cancel_config.connect(self.retriever.request_deliverymen_mapping_exit)
        self.db.mappings_save_failed.connect(self._failed)
        self.db.mappings_load_failed.connect(
            lambda *_: self._unavailable("Não foi possível carregar os vínculos salvos."))
        self.retriever.error.connect(self._unavailable)

    def _unavailable(self, message):
        if self.workflow.gathering_deliverymen_state.active() or self.workflow.retrieving_mappings_state.active():
            self.logger.warning("Courier list unavailable", extra={
                "user_message": message + " Abra Configurar Entregadores para tentar novamente."})
            self.retriever.cancel_mappings.emit()

    def _compare(self):
        self.retriever.check_if_mapping_is_complete(
            self.workflow.property("deliverymen_mappings"), *self.retriever.get_deliverymen())

    def on_deliverymen_received(self):
        self.saved = dict(self.workflow.property("deliverymen_mappings") or [])
        self.retriever.update_mapping_cache(list(self.saved.items()))
        remote, local = self.retriever.get_deliverymen()
        options = choices(local or [])
        by_id = {code: name for name, code in options.items()}
        self.screen.populate_table(
            source_items=remote or [],
            destination_options=[SimpleNamespace(name=label) for label in options],
            default_mappings={key: by_id.get(courier_key(value), "") for key, value in self.saved.items()},
            headers=["Entregadores Velide", "Entregadores Farmax"],
        )
        self.screen.report("" if remote and local else "Confira as listas de entregadores: há uma lista vazia.")

    def validate_mapping(self):
        if self.pending is not None:
            return
        try:
            self.pending = validate_links(self.screen.get_mappings(), self.saved, *self.retriever.get_deliverymen())
        except ValueError as error:
            self.screen.report(str(error))
            return
        self.screen.report("Salvando vínculos…", saving=True)
        try:
            self.db.request_add_many_mappings(list(self.pending.items()))
        except Exception:
            self.logger.exception("Courier save scheduling failed", extra={"diagnostic_only": True})
            self._failed()

    def _failed(self, *_):
        if self.pending is not None:
            self.pending = None
            self.screen.report("Não foi possível salvar os vínculos. Confira as seleções e tente novamente.")

    def on_mapping_success(self):
        count = self.workflow.property("rows_inserted")
        self.saved.update(self.pending)
        self.pending = None
        self.retriever.update_mapping_cache(list(self.saved.items()))
        message = ("Nenhuma alteração para salvar." if count == 0 else "1 vínculo atualizado."
                   if count == 1 else f"{count} vínculos de entregadores atualizados.")
        self.screen.report(message)
        self.logger.info(message, extra={"user_message": message})
        self.retriever.mark_mapping_as_finished()
