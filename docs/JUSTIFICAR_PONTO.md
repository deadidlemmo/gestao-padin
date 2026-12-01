# Justificar Ponto

- **Justificar Ponto** reúne a lista do modelo institucional no menu do servidor.
  Os formulários de Abonada, BH, TRE, Doação de Sangue e os demais registros
  legados continuam pelas mesmas rotas.
- **Esquecimento da marcação** permanece na tabela existente. Assim que é
  registrado, o botão **Declaração** fica disponível, com as marcações
  informadas e sem assinatura eletrônica da chefia. A conferência no relatório
  não assina o documento.
- Os demais motivos novos (capacitação, reunião etc.) entram na fila
  **Deferir Folgas > Analisar justificativas de ponto**. Só administradores
  podem decidir. O PDF de um pedido deferido usa o modelo institucional e as
  imagens de assinatura já configuradas, quando disponíveis. Indeferidos não
  têm PDF assinado.
- O histórico do servidor reúne as três origens. No Relatório de Ponto entram
  as justificativas deferidas e os esquecimentos, com link para a declaração.
  Licença Médica continua distinta de Declaração Médica. Licença Médica e
  Falta Simples preservam a regra anterior de não emitir esse documento.

## Preparar publicação

1. Confirmar a revisão Alembic do ambiente e guardar um backup recente.
2. Testar as migrações em cópia descartável do PostgreSQL. A revisão
   `20261201_just_ponto` cria apenas a tabela nova e requer
   `20261114_form_submission` (proteção contra reenvio).
3. Publicar somente após a migração autorizada. Testar como servidor e
   administrador, sem aprovar nem lançar registros reais durante a validação.

Para reverter, restaurar a **versão anterior do código** primeiro e preservar
a tabela nova. Mesmo que o código anterior não mostre os novos pedidos, eles
ficam no banco. O downgrade da revisão nova remove a tabela e seus pedidos;
não fazê-lo em produção sem backup e autorização explícita.
