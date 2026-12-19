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
  permissão para criar entregas. Se a entrega já foi criada manualmente, não crie outra.
  Antes de iniciar a rota, use **Vincular a uma entrega existente** quando disponível.
  Confira a conexão, o número da venda, o horário e o endereço. Escolha a entrega e clique em
  **Confirmar vínculo**. Se a opção ou a entrega não aparecer, confira a loja e as permissões
  com o responsável. Se já marcou como conferido, use **Histórico → Reabrir pendência**.

O vínculo exige permissão para consultar, criar e editar entregas. Ele só está disponível para
entregas manuais elegíveis, sem vínculo, sem bloqueio e que ainda não saíram para entrega.
O Velide confirma o vínculo para a integração mesmo após reiniciar. Com a venda ativa e o
entregador configurado, a saída e o retorno seguem as mesmas regras de atualização do Farmax
que os demais pedidos. Cancelar a venda no Farmax também pode cancelar a entrega vinculada.

Cada conexão tem seu próprio histórico. Trocar a entrada de novos pedidos não transfere pendências.
O destino padrão é `https://novo.velide.com.br`; outras instalações podem configurar a origem HTTPS
em `api.native.correction_web_url`. O link contém apenas o identificador da loja e do trabalho original.
O painel web precisa incluir a alteração de `BrenoLopesz/velide-server#379`.
