# Atualizações do Windows

Por padrão uma versão é opcional. O usuário pode adiar antes do download.
Se houver falha, pode repetir a consulta ou abrir a versão instalada. Sem
interação o aplicativo abre após seis segundos, se o executável existir.
Depois de instalar, a troca do próprio atualizador exige o script de reinício.

Para definir uma versão mínima, configure a variável do repositório
`MIDDLEWARE_MINIMUM_VERSION` antes de publicar a versão estável. Use o número
da versão, por exemplo `4.5.0`, menor ou igual à versão publicada. Mantenha
esse valor nas próximas publicações para alcançar máquinas que ficaram
offline. O fluxo de publicação inclui a versão e o mínimo no manifesto assinado.
Uma descrição ou tag sozinha não torna a atualização obrigatória.

Depois de receber a política assinada, o atualizador conserva a maior versão
mínima em `output/required-update.json` e confere a assinatura novamente em
cada inicialização. Remover a variável não revoga uma exigência já recebida.
Versão instalada abaixo desse mínimo ou desconhecida exige atualização.
O primeiro uso offline não pode descobrir uma exigência nova. Em caso de
falha ao ler a política salva, restaure a cópia válida com o suporte.

O instalador só é executado após validar a assinatura do manifesto e comparar
o arquivo baixado com a entrada da arquitetura local. Abrir a versão instalada
nunca executa o arquivo baixado.
