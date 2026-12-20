# Pendências de endereço do Farmax

Abra **Pendências** na conexão de origem. Confira o número da venda, o horário e o endereço original.
O contador inclui correções que ainda aguardam confirmação. Uma falha de conexão, sozinha, não prova
que o endereço foi recusado. Cancelamentos conflitantes precisam de conferência.

* **Apenas registrar a conferência:** use **Marcar como conferido, sem enviar**. O registro vai para
  **Histórico** e pode ser reaberto. Essas ações não vinculam uma entrega criada manualmente.
  Sem o vínculo, iniciar ou concluir a rota dessa entrega não atualiza a venda no Farmax.
* **Velide Legado:** primeiro confira no Velide Legado se alguém já criou uma entrega. Se não houver,
  corrija a venda no Farmax.
  **Reler endereço do Farmax** apresenta a diferença; confirme somente depois de verificar os dados.
  A confirmação lê de novo a mesma filial, venda, cliente, horário e itens. A integração guarda o
  envio recusado e uma cópia separada da correção. Se a resposta se perder, somente essa cópia é
  repetida, com a chave original. Edições posteriores não criam outra entrega.
* **Velide:** **Corrigir no Velide** abre o pedido na loja de origem. Entre na mesma loja com
  permissão para criar entregas. A integração confere o resultado automaticamente, mesmo após
  reiniciar. Só um vínculo confirmado no Velide encerra a pendência como entrega localizada.

Cada conexão tem seu próprio histórico. Trocar a entrada de novos pedidos não transfere pendências.
O destino padrão é `https://novo.velide.com.br`; outras instalações podem configurar a origem HTTPS
em `api.native.correction_web_url`. O link contém apenas o identificador da loja e do trabalho original.
O painel web precisa incluir a alteração de `BrenoLopesz/velide-server#379`.
