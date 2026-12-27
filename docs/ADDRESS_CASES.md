# Pendências do Farmax

Com sessão salva e acesso ao ícone ao lado do relógio, a janela fica oculta
após iniciar o painel. Para abrir, clique com o botão direito no ícone e escolha
a conexão. Fechar a janela mantém a integração ativa. **Encerrar integração**
interrompe o monitoramento de todas as conexões.

Os avisos da mesma conexão são agrupados. Abra **Pendências** para ver os
detalhes, mesmo se o Windows não mostrar o aviso. O contador indica pendências;
um pedido pode ter mais de uma. A consulta do painel lê o histórico local.

## Depois de uma interrupção

Confira a última consulta ao Farmax e o último intervalo superior a dois
minutos sem consulta confirmada. Uma demora pode ter outras causas além de
uma parada. O horário anterior pode faltar no primeiro uso desta versão.

* **Viagem encontrada após a saída:** o Farmax já indicava saída ou retorno
  quando o Middleware leu a venda. Compare os horários e o registro de criação,
  se disponíveis, com o histórico do Velide, inclusive entregas manuais,
  canceladas ou excluídas. Se a conexão de origem for desconhecida, confira as
  duas. A seleção para novos pedidos não determina quem recebeu uma venda antiga.
  Não reenvie. Após conferir, use **Marcar como conferido, sem enviar**.
* **Envio sem confirmação:** confira o histórico com o suporte. A ausência na
  lista de entregas ativas não garante que o envio falhou.
* **Consulta atrasada:** confira a conexão com o Farmax. A lista reflete as
  leituras já registradas. Uma viagem ausente da lista pode ainda não ter sido lida.

## Venda ou destino a conferir

* **Fora da área de entrega:** o Velide recusou o processamento. Confira o
  destino enviado, o ponto no mapa e a área de entrega do estabelecimento.
  Se o destino estiver correto e dentro da área, informe o pedido e o
  processamento ao suporte. Esta pendência permite registrar a conferência.
  Não há reenvio, correção de cobertura nem vínculo manual por esta tela.
* **Destino diferente:** a venda foi identificada. A logística continua.
  Confira os destinos no Farmax e no Velide antes de despachar. A integração
  não altera nenhum endereço. Se o Velide não fornecer rua e número atuais,
  a comparação usa o destino original da importação.
* **Entrega ausente no Farmax**, **Itens a confirmar** ou **Horários
  divergentes:** confira a venda e seus itens. A integração repete a leitura.
  Uma entrega ausente, por si só, não comprova cancelamento.
* **Cliente**, **filial**, **data** ou **histórico de criação divergente:**
  confira a identidade original com o suporte. Outros pedidos podem prosseguir.
  A tela não permite remover um bloqueio de segurança.
* **Farmax: atualização parcial:** confira a situação da entrega e dos itens.
  **Conferir pré-venda:** confira a finalização no caixa. Não reabra a venda.

## Rever endereço

Para uma recusa de endereço, confira o número da venda, o horário e o endereço original.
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
