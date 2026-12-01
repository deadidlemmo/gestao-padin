# Justificar Ponto

- **Justificar Ponto** reúne a lista do modelo institucional num formulário.
  As modalidades novas pedem só data e motivo. As modalidades anteriores
  mantêm suas validações, campos específicos e rotas legadas.
- **Esquecimento da marcação** permanece na tabela existente e recebe o
  status persistido **Deferido** no envio. O botão **Declaração** fica
  disponível com os horários informados, sem aplicar a assinatura da chefia.
  A conferência no relatório continua independente.
- Os demais motivos novos (capacitação, reunião etc.) entram na fila
  **Deferir Folgas > Analisar justificativas de ponto**. Só administradores
  podem decidir. O PDF de um pedido deferido usa o modelo institucional e as
  imagens de assinatura já configuradas, quando disponíveis. Indeferidos não
  têm PDF assinado.
- O histórico do servidor reúne as três origens. No Relatório de Ponto entram
  as justificativas deferidas e os esquecimentos, com link para a declaração.
  Licença Médica continua distinta de Declaração Médica. Licença Médica e
  Falta Simples preservam a regra anterior de não emitir esse documento.
- No calendário, agendamentos preservam a visibilidade anterior. Os registros
  individuais de ponto são exibidos ao próprio servidor e à administração,
  sem expor motivos médicos aos colegas.

## Preparar publicação

1. Confirmar a revisão Alembic do ambiente e guardar um backup recente.
2. Testar a migração em uma restauração isolada do backup. A revisão
   `20261201_just_ponto_simples` segue `20261201_just_ponto`, torna os
   horários das justificativas opcionais e regulariza exclusivamente os
   esquecimentos com marcações. Nenhum horário antigo é modificado.
3. Publicar somente após a migração autorizada. Testar como servidor e
   administrador, sem aprovar nem lançar registros reais durante a validação.

Antes de liberar novos pedidos, preparar uma versão de retorno que conserve
a leitura de horários opcionais. A versão anterior à simplificação formata
os horários como obrigatórios e **não deve ser redeployada diretamente** após
a entrada de pedidos sem horários. Preservar os registros no banco durante
a reversão. O downgrade da simplificação é bloqueado enquanto existirem
justificativas sem horário.
