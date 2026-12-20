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
* **Velide, se já existe uma entrega manual:** antes de iniciar a rota, abra **Pendências** no
  Middleware, selecione a venda e clique em **Vincular a uma entrega existente**. Confira a conexão,
  o endereço e o horário. Selecione a entrega correta e clique em **Confirmar vínculo**. Se a venda
  já foi conferida, use **Histórico → Reabrir pendência** primeiro.
* **Velide, se ainda não existe entrega:** **Corrigir no Velide** abre a correção de endereço no
  navegador. Entre na loja de origem com permissão para criar entregas.

O vínculo exige uma venda ativa na mesma filial e uma entrega manual da mesma loja, pendente,
sem bloqueio, sem vínculo e sem saída anterior. Se nenhuma opção corresponder à venda, volte
sem confirmar. Não crie outra entrega para a mesma venda. Se a resposta se perder, aguarde a
sincronização e confira o **Histórico**. A integração recupera o vínculo mesmo após reiniciar.

Com o entregador configurado, a saída e o retorno seguem as regras de atualização do Farmax.
Cancelar a venda também pode cancelar a entrega vinculada. O vínculo não transfere pedidos
entre o Velide Legado e o Velide.

Para habilitar o vínculo, instale a API de `BrenoLopesz/velide-server#380`. Além das permissões
usuais da integração, a conta da conexão precisa de `delivery.read` para consultar as entregas e
`delivery.update` para confirmar. A seleção e a confirmação acontecem no Middleware.

Cada conexão tem seu próprio histórico. Trocar a entrada de novos pedidos não transfere pendências.
Para **Corrigir no Velide**, o destino padrão é `https://novo.velide.com.br`; outras instalações podem configurar a origem HTTPS
em `api.native.correction_web_url`. O link contém apenas o identificador da loja e do trabalho original.
O painel web precisa incluir a alteração de `BrenoLopesz/velide-server#379`.
